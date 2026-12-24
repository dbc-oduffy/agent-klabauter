"""test_directives_review_scale — direct unit coverage of
`coordinator_core.workstream_complete.directives_review.decide_review_scale`
(the diff-shape row-selection table, SKILL.md:413-426), plus (below,
`# --- C5 ---`) the C5 disk-measurement wiring
(`coordinator_core.workstream_complete.review_scale_inputs.measure_review_scale_inputs`
/ `brief()`'s backfill of `gross_loc`/`commit_count`/`surface_count`).

Spec backlink: pln-chain-end-review-scale-wire-de-23a81a,
chunk C1(b). Pins the tri-state-input contract that chunk introduces: every
row-4/5 input (`gross_loc`, `code_loc`, `commit_count`, `surface_count`,
`executor_dispatched`, `shared_schema_touched` -- `chain_partition_verdict`
and row 6 are gone, state/kill-ledger.md K-007, 2026-08-19) is
independently representable as "not yet resolved" (`None`), distinct
from a resolved falsy value — and an unresolved input that could still
change the selected row must yield the explicit unresolved outcome
(`resolved=False`, `row=None`, `partition_mandatory=False`), never a
silent per-session row. This is the regression pin for the defect the
plan's Problem section names: `chain_diff_trivial=None` used to resolve
toward LESS review on a chain terminal while its own docstring called that
"conservative" — the opposite of true.

C4 (docs/plans/2026-08-03-chain-end-review-scale-wiring.md) owns the
end-to-end coverage through `wsc.brief()`; this file only exercises the
pure function directly, per that plan's own chunk split.

C5 (docs/plans/2026-08-08-the-engine-asks-for-facts-it-already-holds.md)
adds coverage for the disk-measurement half: `gross_loc`/`commit_count`/
`surface_count` were pure `decisions.get()` passthrough at the
`decide_review_scale` call site inside `brief()`, which is why
`jp-review-scale` fired unresolved on a normal close. See
`coordinator_core.workstream_complete._measure_session_review_scale_inputs`'s
own docstring for the range-resolution shape (mirrors
`backlog_grind_assemble.readers_mise._measure_range`, the plan's named
reference implementation).
"""

from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import coordinator_core.workstream_complete as wsc
from coordinator_core.testing import git_setup
from coordinator_core.session_hub_path import session_dir_for
from coordinator_core.ops.ceremony.wsc_disposition import (
    LEGACY_PREDECESSOR_CONSUMED,
    PREDECESSOR_CONSUMED,
    SINGLE_SESSION,
)
from coordinator_core.session import core as _session_core
from coordinator_core.session import scope as _session_scope
from coordinator_core.temp_layout import managed_temp_dir
from coordinator_core.workstream_complete import directives_review, judgments
from coordinator_core.workstream_complete.directives_review import (
    decide_review_scale,
)

_SINGLE_SESSION = SINGLE_SESSION
_CHAIN_TERMINAL = PREDECESSOR_CONSUMED
_LEGACY_CHAIN_TERMINAL = LEGACY_PREDECESSOR_CONSUMED

# A fully-resolved, small/non-triggering baseline for every row-3/4 input —
# individual tests override only the field(s) under test.
_RESOLVED_SMALL = dict(
    gross_loc=10,
    code_loc=10,
    commit_count=1,
    surface_count=1,
    executor_dispatched=False,
    shared_schema_touched=False,
)


# ---------------------------------------------------------------------------
# Row 1/2 — per-session, no chain-end, no brightline, no row-3 trigger
# ---------------------------------------------------------------------------


def test_row1_doc_only_no_code_touched():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "code_loc": 0},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.resolved is True
    assert decision.row == 1
    assert decision.scale == "none"
    assert decision.partition_mandatory is False


def test_row2_small_fix_under_ceiling():
    decision = decide_review_scale(**_RESOLVED_SMALL, chain_disposition=_SINGLE_SESSION)
    assert decision.resolved is True
    assert decision.row == 2
    assert decision.scale == "none"
    assert decision.commit_message_names_change is True


# ---------------------------------------------------------------------------
# Row 3 — executor dispatched / >50 LOC code / shared schema touched
# ---------------------------------------------------------------------------


def test_row3_executor_dispatched():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "executor_dispatched": True},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.row == 3
    assert decision.scale == "code-reviewer"
    assert decision.partition_mandatory is False


def test_row3_code_loc_over_small_fix_ceiling():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "code_loc": 51},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.row == 3


def test_row3_shared_schema_touched():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "shared_schema_touched": True},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.row == 3


# ---------------------------------------------------------------------------
# Row 4 — session-scoped big-diff brightline, fires regardless of chain
# disposition, and outranks row 3.
# ---------------------------------------------------------------------------


def test_row4_gross_loc_over_brightline():
    """C5, 2026-08-11: row 4 reads `code_loc`, not `gross_loc` (C2) -- a
    `gross_loc` bump alone (code_loc still small) must NOT trip row 4."""
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "gross_loc": 500},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.row == 2

    decision_code_loc = decide_review_scale(
        **{**_RESOLVED_SMALL, "code_loc": 500},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision_code_loc.row == 4
    assert decision_code_loc.scale == "partitioned"
    assert decision_code_loc.partition_mandatory is True


def test_row4_commit_count_over_brightline():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "commit_count": 5},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.row == 4


def test_row4_surface_count_over_brightline():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "surface_count": 4},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.row == 4


def test_row4_outranks_row3_even_when_row3_would_also_fire():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "code_loc": 500, "executor_dispatched": True},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.row == 4


# ---------------------------------------------------------------------------
# Row 5 — the chain-terminal row, keyed on the session-scoped brightline
# alone. Row 6 (keyed on the removed chain-scoped verdict) is gone
# (state/kill-ledger.md K-007, 2026-08-19).
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Row 4 must be evaluable on a chain terminal — the fix for the defect
# where such a close silently under-reported to unresolved/
# partition_mandatory=False even when the session's own diff emphatically
# hit the row-4 brightline. Precedence is now 4 > (chain-terminal-
# unresolved) > 5 > 3 > 1 > 2 (state/kill-ledger.md K-007, 2026-08-19).
# ---------------------------------------------------------------------------


def test_non_chain_terminal_row_selections_unchanged_by_hoist():
    """Regression guard: hoisting the brightline computation above the
    is_chain_terminal branch must not change any non-chain-terminal row
    selection (rows 1/2/3/4)."""
    row1 = decide_review_scale(
        **{**_RESOLVED_SMALL, "code_loc": 0, "executor_dispatched": False, "shared_schema_touched": False},
        chain_disposition=_SINGLE_SESSION,
    )
    assert row1.row == 1
    row2 = decide_review_scale(**_RESOLVED_SMALL, chain_disposition=_SINGLE_SESSION)
    assert row2.row == 2
    row3 = decide_review_scale(
        **{**_RESOLVED_SMALL, "executor_dispatched": True},
        chain_disposition=_SINGLE_SESSION,
    )
    assert row3.row == 3
    row4 = decide_review_scale(
        **{**_RESOLVED_SMALL, "code_loc": 500},
        chain_disposition=_SINGLE_SESSION,
    )
    assert row4.row == 4


# ---------------------------------------------------------------------------
# Unresolved outcome — the silent-lenient-fallback kill switch. Every
# assertion below must yield resolved=False, row=None, scale="unresolved",
# partition_mandatory=False — NEVER a silent per-session row.
# ---------------------------------------------------------------------------


def test_known_true_brightline_input_still_resolves_row4_even_with_other_inputs_absent():
    """A single input that is ALREADY known to trip the brightline
    (code_loc >= threshold, C5's row-4 input since C2) resolves row 4 even
    though a sibling input (surface_count) is unresolved — short-circuit on
    a known-true OR branch, not a blanket "any None anywhere means
    unresolved" rule."""
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "code_loc": 500, "surface_count": None},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.resolved is True
    assert decision.row == 4


def test_unresolved_when_row4_metrics_absent_on_single_session():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "gross_loc": None, "commit_count": None, "surface_count": None},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.resolved is False
    assert decision.row is None


def test_unresolved_when_row3_inputs_absent_after_row4_ruled_out():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "executor_dispatched": None},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.resolved is False
    assert decision.row is None


def test_known_true_row3_input_absent_code_loc_now_blocks_on_row4_c5_finding():
    """C5, 2026-08-11 FINDING, restored 2026-08-11 (C7's reorder reverted per
    reviewer finding P1): since C2 pointed row 4's brightline at `code_loc`
    (previously `gross_loc`), an unresolved `code_loc` blocks row 4's own
    resolution check -- which runs BEFORE row 3 is ever evaluated -- even
    when `executor_dispatched=True` is independently known and would
    resolve row 3 outright. This is deliberate, not the C5-era regression it
    first looked like: row 3 is a strictly smaller review obligation than
    row 4, so resolving to row 3 while row 4's metrics are genuinely
    unmeasured would fail toward LESS review -- exactly the direction this
    module's negative-spec forbids. C7 briefly reordered this to fail open
    toward row 3; that reorder is reverted. An unresolved code_loc leaves
    the whole decision unresolved (asks), never falls through to row 3."""
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "executor_dispatched": True, "code_loc": None},
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.resolved is False
    assert decision.row is None
    assert "code_loc" in decision.reason


def test_unresolved_reason_names_the_unresolved_inputs():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "code_loc": None, "commit_count": None, "surface_count": None},
        chain_disposition=_SINGLE_SESSION,
    )
    assert "code_loc" in decision.reason
    assert "commit_count" in decision.reason
    assert "surface_count" in decision.reason


# ---------------------------------------------------------------------------
# `baton_count` — 2026-08-04 sizing (`state/sizings/2026-08-04-mise-run-
# record-should-carry-baton-count.yaml`), source memo
# `cross-repo/inbox/2026-08-04-example-retrieval-repo-em-brightline-partition-
# mandatory-does-not-halt.md`. `None` (every existing caller's implicit
# default) must leave every row selection above byte-identical; a resolved
# `>= 2` is a MULTIPLIER on the row-4 brightline, never a forced partition,
# and FLOORS the outcome away from the no-review rows (1/2).
# shell-doc-ok: the backticked comparison above is a Python boolean
# expression, not a shell version constraint.
# ---------------------------------------------------------------------------


def test_baton_count_none_leaves_row1_unchanged():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "code_loc": 0},
        chain_disposition=_SINGLE_SESSION,
        baton_count=None,
    )
    assert decision.row == 1
    assert decision.scale == "none"


def test_baton_count_none_leaves_row2_unchanged():
    decision = decide_review_scale(
        **_RESOLVED_SMALL,
        chain_disposition=_SINGLE_SESSION,
        baton_count=None,
    )
    assert decision.row == 2
    assert decision.scale == "none"


def test_baton_count_none_leaves_row4_brightline_unchanged():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "gross_loc": 499},
        chain_disposition=_SINGLE_SESSION,
        baton_count=None,
    )
    assert decision.row != 4, "499 alone must not trip the brightline with no multiplier"


def test_baton_count_one_behaves_identically_to_none():
    with_none = decide_review_scale(**_RESOLVED_SMALL, chain_disposition=_SINGLE_SESSION, baton_count=None)
    with_one = decide_review_scale(**_RESOLVED_SMALL, chain_disposition=_SINGLE_SESSION, baton_count=1)
    assert with_none.row == with_one.row
    assert with_none.scale == with_one.scale


def test_baton_count_multiplier_trips_brightline_that_raw_metrics_do_not():
    # 260 * 2 = 520 >= 500 -- would NOT trip on its own.
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "code_loc": 260},
        chain_disposition=_SINGLE_SESSION,
        baton_count=2,
    )
    assert decision.row == 4
    assert decision.scale == "partitioned"
    assert decision.partition_mandatory is True
    assert "baton_count=2" in decision.reason


def test_baton_count_multiplier_does_not_force_partition_on_a_trivial_run():
    # Multiplier, not force-partition: a genuinely tiny 2-baton run must
    # still be able to land below the brightline once multiplied.
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "gross_loc": 1, "commit_count": 1, "surface_count": 1},
        chain_disposition=_SINGLE_SESSION,
        baton_count=2,
    )
    assert decision.row != 4, "a trivial 2-baton run must not be force-partitioned by the multiplier alone"


def test_baton_count_floors_row1_to_code_reviewer():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "gross_loc": 1, "commit_count": 1, "surface_count": 1, "code_loc": 0},
        chain_disposition=_SINGLE_SESSION,
        baton_count=2,
    )
    assert decision.row not in (1, 2), "a resolved baton_count>=2 must never resolve to a no-review row"
    assert decision.row == 3
    assert decision.scale == "code-reviewer"
    assert decision.partition_mandatory is False


def test_baton_count_floors_row2_to_code_reviewer():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "gross_loc": 1, "commit_count": 1, "surface_count": 1},
        chain_disposition=_SINGLE_SESSION,
        baton_count=3,
    )
    assert decision.row not in (1, 2)
    assert decision.row == 3
    assert decision.scale == "code-reviewer"
    assert "baton_count=3" in decision.reason


def test_baton_count_does_not_alter_an_already_resolved_row3():
    decision = decide_review_scale(
        **{**_RESOLVED_SMALL, "gross_loc": 1, "commit_count": 1, "surface_count": 1, "executor_dispatched": True},
        chain_disposition=_SINGLE_SESSION,
        baton_count=2,
    )
    assert decision.row == 3
    assert decision.scale == "code-reviewer"
    assert decision.partition_mandatory is False


# ---------------------------------------------------------------------------
# --- C5 --- gross_loc/commit_count/surface_count are no longer pure
# `decisions.get()` passthrough at `brief()`'s `decide_review_scale` call
# site: `_measure_session_review_scale_inputs` backfills them from disk,
# following `backlog_grind_assemble.readers_mise`'s shipped shape.
# ---------------------------------------------------------------------------


_NO_CONSOLE = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _run_git(args: list[str], cwd: str) -> None:
    git_setup.run(["git", *args], cwd=cwd, check=True, capture_output=True, **_NO_CONSOLE)


#: The repo's own `init` commit is backdated to a fixed point well in the
#: past (rather than left at "now") so tests can anchor `session_start_time`
#: a few minutes ago and reliably exclude it from `git log --since=...` —
#: without backdating, a fast test run's `init` commit and its
#: `session_start_time` land in the same second and the inclusion/exclusion
#: becomes a coin flip.
_PRE_SESSION_COMMIT_DATE = "2000-01-01T00:00:00+00:00"

#: Commits are attributed to a session by `Session-Id` trailer, never by a
#: `--since` window over the branch — on a shared worktree a time window
#: sweeps every concurrent peer's commits into this session's measurement.
_SESSION_ID = "11111111-2222-3333-4444-555555555555"
_PEER_SESSION_ID = "99999999-8888-7777-6666-555555555555"


def _commit_as(root: Path, message: str, session_id: str) -> None:
    _run_git(["commit", "-q", "-m", f"{message}\n\nSession-Id: {session_id}"], str(root))


def _init_git_repo(root: Path) -> None:
    _run_git(["init", "-q"], str(root))
    _run_git(["config", "user.email", "t@example.com"], str(root))
    _run_git(["config", "user.name", "t"], str(root))
    # `root` may be a managed_temp_dir, whose `.owner.json` stamp is not session work.
    (root / ".git" / "info" / "exclude").write_text(".coordinator-local/\n.owner.json\n", encoding="utf-8")
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    _run_git(["add", "a.py"], str(root))
    git_setup.run(
        ["git", "commit", "-q", "-m", "init"],
        cwd=str(root),
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_AUTHOR_DATE": _PRE_SESSION_COMMIT_DATE,
            "GIT_COMMITTER_DATE": _PRE_SESSION_COMMIT_DATE,
        },
        **_NO_CONSOLE,
    )


def _measure(root, session_id, stage_paths, slices=None):
    """Seed `session_id`'s head_at_start at the repo's root commit, read the window, measure."""
    from coordinator_core.workstream_complete import review_scale_inputs, session_history

    if session_id:
        floor = subprocess.run(
            ["git", "rev-list", "--max-parents=0", "HEAD"],
            cwd=str(root), check=True, capture_output=True, text=True, **_NO_CONSOLE,
        ).stdout.split()[0]
        claim = session_dir_for(Path(root) / ".git", session_id)
        claim.mkdir(parents=True, exist_ok=True)
        (claim / "head_at_start").write_text(floor + "\n", encoding="utf-8")
    history = session_history.read_session_history(Path(root), session_id)
    result = review_scale_inputs.measure_review_scale_inputs(Path(root), history, stage_paths)
    if slices is not None:
        slices.extend(result.commit_slices)
    return result.quadruple


def _session_authored_paths(root, session_start_time):
    """The stage_paths `brief()` derives for the caller: session-authored files net of known-concurrent peers."""
    from coordinator_core.workstream_complete import directives_commit_tail, directives_memo_lifecycle

    return [
        row["path"]
        for row in directives_memo_lifecycle.classify_session_authored_files(
            root,
            session_start_time,
            known_concurrent_paths=directives_commit_tail.resolve_known_concurrent_paths(root, _SESSION_ID),
        )
        if row.get("session_authored")
    ]


def test_measure_session_review_scale_inputs_resolves_over_uncommitted_diff(tmp_path):
    """(1) A resolved range produces resolved measurements that carry
    `decide_review_scale` to a resolved, non-`jp-review-scale`-firing
    decision — this session's own working-tree diff, no commits yet."""
    _init_git_repo(tmp_path)
    (tmp_path / "new_work.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

    gross_loc, code_loc, commit_count, surface_count = _measure(tmp_path, _SESSION_ID, ["new_work.py"])
    assert commit_count == 0
    assert gross_loc is not None and gross_loc > 0
    assert surface_count == 1

    decision = decide_review_scale(
        gross_loc=gross_loc,
        code_loc=code_loc,
        commit_count=commit_count,
        surface_count=surface_count,
        executor_dispatched=False,
        shared_schema_touched=False,
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.resolved is True
    assert decision.row in (1, 2)
    assert wsc.build_review_scale_judgment_point(decision) is None


def test_measure_session_review_scale_inputs_none_when_session_id_unresolved():
    """(2) An unresolvable measurement (no `session_id`, so no commit can be
    attributed to this session) still surfaces `jp-review-scale` with its
    reason — never a default verdict, never a silent single-reviewer
    fallthrough, and above all never the whole shared worktree scored as
    this session's own diff."""
    gross_loc, code_loc, commit_count, surface_count = _measure(Path("."), "", [])
    assert (gross_loc, code_loc, commit_count, surface_count) == (None, None, None, None)

    decision = decide_review_scale(
        gross_loc=gross_loc,
        code_loc=code_loc,
        commit_count=commit_count,
        surface_count=surface_count,
        # C7, 2026-08-11: `executor_dispatched=None`, not True. Rows 1-3 are now
        # evaluated before row 4's metrics can block, so a known-true row-3 input
        # would resolve this decision on its own and the test would stop
        # exercising what its docstring claims. Leaving it unknown is what keeps
        # the unresolvable-MEASUREMENT case the thing under test.
        executor_dispatched=None,
        shared_schema_touched=False,
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.resolved is False

    jp = wsc.build_review_scale_judgment_point(decision)
    assert jp is not None
    assert "review-scale" in jp["id"]
    assert decision.reason in jp.get("evidence", "") or decision.reason


def test_measure_session_review_scale_inputs_counts_committed_and_uncommitted_together():
    """Both halves of this session's change set are counted: its own landed
    commits (summed per-commit, never over a `base..HEAD` range that would
    span interleaved peer commits) AND its still-uncommitted files. Step 6
    asks before `d-run-wsc-tail` commits, so undercounting the uncommitted
    half would reproduce the exact defect this chunk fixes — and untracked
    files must count, since a session whose whole output is new `state/`
    artifacts is invisible to `git diff`."""
    with managed_temp_dir("directives-review-scale-") as root:
        _init_git_repo(root)
        session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

        (root / "b.py").write_text("z = 3\n", encoding="utf-8")
        _run_git(["add", "b.py"], str(root))
        _commit_as(root, "session commit", _SESSION_ID)
        (root / "c.py").write_text("w = 4\n", encoding="utf-8")

        # (review-integrator finding 3) `uncommitted_paths` is passed
        # explicitly, fixture-derived, rather than left to the default
        # `classify_session_authored_files` derivation — that heuristic is
        # itself under test elsewhere, and letting this assertion depend on
        # it couples `gross_loc == 2` to a module this test does not guard.
        gross_loc, code_loc, commit_count, surface_count = _measure(root, _SESSION_ID, ["c.py"])
        assert commit_count == 1
        assert gross_loc == 2
        assert code_loc == 2
        assert surface_count is not None and surface_count >= 1


def test_measure_session_review_scale_inputs_excludes_peer_work_on_a_shared_worktree():
    """The regression guard for bug `2026-08-10-workstream-complete-measures-
    review-scal-a52c3f9d55d2`: a concurrent peer's commits and its dirty
    files must not land in THIS session's brightline inputs. Measured live,
    the unguarded form scored one session's 96-line diff at 1775 LOC across
    5 surfaces of peers' in-flight work, forcing a spurious
    PARTITION-MANDATORY and inviting a review attestation over changes the
    closing session never authored."""
    with managed_temp_dir("directives-review-scale-") as root:
        _init_git_repo(root)
        session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

        (root / "peer_committed.py").write_text("\n".join(f"p{i} = {i}" for i in range(40)) + "\n", encoding="utf-8")
        _run_git(["add", "peer_committed.py"], str(root))
        _commit_as(root, "peer commit", _PEER_SESSION_ID)

        (root / "mine.py").write_text("m = 1\n", encoding="utf-8")
        _run_git(["add", "mine.py"], str(root))
        _commit_as(root, "my commit", _SESSION_ID)

        gross_loc, code_loc, commit_count, surface_count = _measure(root, _SESSION_ID, [])
        assert commit_count == 1
        assert gross_loc == 1
        assert code_loc == 1

        peer_loc, peer_code_loc, peer_commits, _ = _measure(root, _PEER_SESSION_ID, [])
        assert peer_commits == 1
        assert peer_loc == 40
        assert peer_code_loc == 40


# ---------------------------------------------------------------------------
# (review-integrator, slice B) `_split_tracked`/`_count_lines` direct unit
# coverage, and the `None`-propagation contract slice A introduced: a git or
# file-read failure inside either helper must surface as the FULL
# `(None, None, None, None)` quadruple from
# `_measure_session_review_scale_inputs` (C5, 2026-08-11: extended to
# include `code_loc`), never a partially-populated or zeroed one standing
# in for a failure.
# ---------------------------------------------------------------------------


def test_split_tracked_partitions_mixed_tracked_and_untracked_with_normalization():
    """Direct unit test of `_split_tracked`'s happy path: a mixed
    tracked+untracked list partitions correctly, and a Windows-style
    backslash path is normalized (`git ls-files` itself emits forward
    slashes) before the tracked/untracked comparison."""
    with managed_temp_dir("directives-review-scale-") as root:
        _init_git_repo(root)
        (root / "sub").mkdir()
        (root / "sub" / "tracked.py").write_text("x = 1\n", encoding="utf-8")
        _run_git(["add", "sub/tracked.py"], str(root))
        _commit_as(root, "add tracked", _SESSION_ID)
        (root / "untracked.py").write_text("y = 1\n", encoding="utf-8")

        tracked, untracked = wsc._split_tracked(root, ["sub\\tracked.py", "untracked.py"])
        assert tracked == ["sub\\tracked.py"]
        assert untracked == ["untracked.py"]


def test_measure_session_review_scale_inputs_counts_backslash_tracked_modified_file():
    """`_split_tracked` normalizes
    paths into its OWN `ls-files` pathspec but used to return `tracked`
    built from the caller's original, unnormalized paths -- which
    `_measure_session_review_scale_inputs` then fed straight into a second
    `git diff --numstat` pathspec. On a path containing a backslash
    separator, that second pathspec silently failed to match, undercounting
    `gross_loc`/`code_loc` for the file -- the exact defect class the fix
    was meant to close, one call site downstream. Regression pin: a tracked,
    modified file passed with a backslash separator must still contribute
    its diff lines."""
    with managed_temp_dir("directives-review-scale-") as root:
        _init_git_repo(root)
        session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)
        (root / "sub").mkdir()
        (root / "sub" / "tracked.py").write_text("x = 1\n", encoding="utf-8")
        _run_git(["add", "sub/tracked.py"], str(root))
        _commit_as(root, "add tracked", _SESSION_ID)
        (root / "sub" / "tracked.py").write_text("x = 1\ny = 2\n", encoding="utf-8")

        gross_loc, code_loc, commit_count, surface_count = _measure(root, _SESSION_ID, ["sub\\tracked.py"])
        assert gross_loc == 2
        assert code_loc == 2
        assert commit_count == 1
        assert surface_count == 1


def test_measure_session_review_scale_inputs_expands_untracked_directory():
    """An untracked DIRECTORY in the dirty set must be expanded to the files
    beneath it, not passed to `_count_lines` as if it were a file.

    Regression pin (observed live 2026-08-19 on a strang-03 close): `git
    status --porcelain` collapses a wholly-untracked directory to a single
    trailing-slash entry, and `classify_session_authored_files` passes that
    entry straight through. Opening a directory raises `OSError`, which
    `_count_lines` converts to `None`, which collapsed the ENTIRE four-tuple
    to unresolved -- so one peer's untracked scratch directory sitting in the
    tree erased this session's own brightline inputs and `decide_review_scale`
    returned `resolved=False`. That fails toward reviewing LESS, the exact
    direction `_measure_session_review_scale_inputs`'s negative-spec forbids.
    """
    with managed_temp_dir("directives-review-scale-") as root:
        _init_git_repo(root)
        session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)
        (root / "seed.py").write_text("x = 1\n", encoding="utf-8")
        _run_git(["add", "seed.py"], str(root))
        _commit_as(root, "seed", _SESSION_ID)

        brief_dir = root / "briefs" / "a-peer-brief"
        brief_dir.mkdir(parents=True)
        (brief_dir / "one.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
        (brief_dir / "two.py").write_text("c = 3\n", encoding="utf-8")

        gross_loc, code_loc, commit_count, surface_count = _measure(root, _SESSION_ID, ["briefs/a-peer-brief/"])

        assert (gross_loc, code_loc, commit_count, surface_count) != (None, None, None, None), (
            "an untracked directory collapsed the whole measurement to unresolved"
        )
        assert gross_loc == 4, gross_loc
        assert code_loc == 4, code_loc
        assert commit_count == 1


def test_measure_session_review_scale_inputs_exhausted_walk_budget_trips_brightline():
    """An untracked tree too large to enumerate exactly must resolve the
    brightline UPWARD, never collapse it.

    `_expand_untracked` stops walking once the shared budget is spent, so the
    counted LOC becomes a floor rather than a total. Reporting that floor
    as-is would read as a small diff and select LESS review — the same
    failure direction as the `None` collapse this walk replaced. So an
    exhausted budget raises the reported LOC to the row-4 threshold, on the
    reasoning that a directory too large to measure IS a big diff.

    Regression pin: if a future change lowers the raise, drops it, or
    restores a `None` return on overflow, `decide_review_scale` silently
    stops selecting `partitioned` for the largest diffs in the fleet."""
    with managed_temp_dir("directives-review-scale-") as root:
        _init_git_repo(root)
        session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)
        (root / "seed.py").write_text("x = 1\n", encoding="utf-8")
        _run_git(["add", "seed.py"], str(root))
        _commit_as(root, "seed", _SESSION_ID)

        big = root / "big"
        big.mkdir()
        for index in range(6):
            (big / f"f{index}.py").write_text("x = 1\n", encoding="utf-8")

        original_budget = wsc._UNTRACKED_WALK_BUDGET
        wsc._UNTRACKED_WALK_BUDGET = 3
        try:
            gross_loc, code_loc, _commit_count, _surface_count = _measure(root, _SESSION_ID, ["big/"])
        finally:
            wsc._UNTRACKED_WALK_BUDGET = original_budget

        assert code_loc is not None, "an exhausted budget collapsed the measurement"
        assert code_loc >= directives_review._BRIGHTLINE_LOC, code_loc
        assert gross_loc >= directives_review._BRIGHTLINE_LOC, gross_loc

        decision = directives_review.decide_review_scale(
            gross_loc=gross_loc,
            code_loc=code_loc,
            commit_count=1,
            surface_count=1,
            executor_dispatched=False,
            shared_schema_touched=False,
            chain_disposition="single-session",
        )
        assert decision.partition_mandatory is True


def test_count_lines_unreadable_path_returns_none(tmp_path):
    """(review-integrator finding 1, half 2) `_count_lines` on a path that
    does not exist on disk returns `None`, never a zero standing in for the
    unreadable file."""
    missing = tmp_path / "does_not_exist.py"
    assert wsc._count_lines(missing) is None


def test_measure_session_review_scale_inputs_propagates_none_on_split_tracked_git_failure():
    """(review-integrator finding 1, half 1 -- slice A P1 regression guard)
    A `git ls-files` failure inside `_split_tracked` must propagate as the
    FULL `(None, None, None)` triple from `_measure_session_review_scale_
    inputs` -- the pre-fix behaviour this pins against silently fell back to
    `(list(paths), [])`, scoring the untracked share of `paths` at zero LOC
    while still returning a real, resolved-looking triple."""
    with managed_temp_dir("directives-review-scale-") as root:
        _init_git_repo(root)
        (root / "present.py").write_text("x = 1\n", encoding="utf-8")

        original = wsc._split_tracked
        wsc._split_tracked = lambda _root, _paths: None
        try:
            result = _measure(root, _SESSION_ID, ["present.py"])
        finally:
            wsc._split_tracked = original

        assert result == (None, None, None, None)


def test_measure_session_review_scale_inputs_propagates_none_on_unreadable_untracked_file():
    """(review-integrator finding 1, half 2) An untracked path that
    `_count_lines` cannot read (here: it does not exist on disk, e.g. a race
    with a peer's write or a staged-for-deletion path) must propagate as the
    FULL `(None, None, None)` triple, never a triple with the unreadable
    file's contribution silently scored as zero."""
    with managed_temp_dir("directives-review-scale-") as root:
        _init_git_repo(root)
        session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

        result = _measure(root, _SESSION_ID, ["missing_untracked.py"])
        assert result == (None, None, None, None)


def test_measure_session_review_scale_inputs_no_owned_commits_and_none_session_start_time():
    """(review-integrator finding 4) `session_id` resolved but owning zero
    commits, combined with `session_start_time=None`, must NOT raise --
    `classify_session_authored_files` handles a `None` start time
    explicitly, degrading every non-keep-listed, non-known-concurrent file
    to `session_authored: False` rather than raising. With no dirty files in
    the fixture, that degrades to an empty uncommitted set, so this is a
    genuinely successful measurement of an empty change set: `(0, 0, 0)`,
    not a `None` triple."""
    with managed_temp_dir("directives-review-scale-") as root:
        _init_git_repo(root)

        result = _measure(root, _SESSION_ID, [])
        assert result == (0, 0, 0, 0)


# ---------------------------------------------------------------------------
# (3) Structural — no threshold constant is redeclared anywhere in this
# package. `_BRIGHTLINE_LOC`/`_BRIGHTLINE_COMMITS`/`_BRIGHTLINE_SURFACES`
# are declared exactly once, in `directives_review.py` — this chunk's own
# `_measure_session_review_scale_inputs` supplies MEASUREMENTS and calls
# `decide_review_scale`; it never redeclares or re-derives the predicate.
# ---------------------------------------------------------------------------

_THRESHOLD_CONSTANT_NAMES = ("_BRIGHTLINE_LOC", "_BRIGHTLINE_COMMITS", "_BRIGHTLINE_SURFACES")


def test_no_threshold_constant_redeclared_anywhere_in_package():
    package_dir = Path(directives_review.__file__).parent
    for name in _THRESHOLD_CONSTANT_NAMES:
        declaring_files = []
        for py_file in package_dir.glob("*.py"):
            text = py_file.read_text(encoding="utf-8")
            if f"\n{name} = " in text or text.startswith(f"{name} = "):
                declaring_files.append(py_file.name)
        assert declaring_files == ["directives_review.py"], (
            f"{name} must be declared exactly once, in directives_review.py; found in {declaring_files}"
        )


# ---------------------------------------------------------------------------
# (4) AC9 regression guard — completion-nature-classification remains a
# judgment point after this chunk's decisions-resolution change, and no
# in-op subagent dispatch is introduced anywhere on this path.
# ---------------------------------------------------------------------------


def test_completion_nature_classification_judgment_point_still_present():
    jp = judgments.build_completion_nature_classification_judgment_point()
    assert jp["id"] == "completion-nature-classification"


def test_no_subagent_dispatch_introduced_on_the_review_scale_measurement_path():
    source = Path(wsc.__file__).read_text(encoding="utf-8")
    forbidden_tokens = ("dispatch_subagent", "Task(", "claude_agent_sdk", "spawn_agent")
    for token in forbidden_tokens:
        assert token not in source, f"{token!r} must not appear on the review-scale measurement path"


# ---------------------------------------------------------------------------
# --- C1 (docs/plans/2026-08-08-the-second-close-re-measures-the-first-c.md)
# --- build_review_brightline_gate_directive range-floor coverage.
#
# The defect: the mid-chain brightline directive emitted `["--session-id",
# session_id]` with NO range, so the gate fell back to its own default
# (`merge-base(origin/main, HEAD)..HEAD`) and re-measured every commit a
# prior close in the SAME session already reviewed. AC5's fixture (multiple
# trail records in one session) below reproduces that live failure and must
# FAIL against pre-fix code (a builder that ignores `trail_records` entirely
# would never floor the range and this test would see the un-floored
# two-element argv instead of a three-element, floored one).
#
# AC2 is the regression that matters most (nearly every close): with no
# trail records supplied — the ordinary single-close path — the emitted
# argv must stay byte-identical to today's `["--session-id", session_id]`.
# That case is tested FIRST, per the dispatch brief.
# ---------------------------------------------------------------------------

from coordinator_core.workstream_complete.directives_review import (
    build_review_brightline_gate_directive,
    resolve_mid_chain_review_scope,
)


def test_no_prior_trail_record_argv_is_byte_identical_to_today():
    """AC2 — the ordinary single-close path (no trail records at all, the
    shape `workstream_complete/__init__.py`'s current call site still uses)
    must emit the exact same two-element argv as before this chunk."""
    directive = build_review_brightline_gate_directive("sess-abc123")
    assert directive["args"] == ["--session-id", "sess-abc123"]
    assert directive["cli"] == "review-brightline-gate"


def test_partial_floor_kwargs_also_falls_back_to_todays_argv():
    """A caller supplying only SOME of the four floor kwargs (not all four)
    must not partially floor the range — the builder requires every one of
    `trail_records`/`chain_tip_sha`/`is_ancestor`/`session_start_sha` before
    it will compute anything, else it degrades to today's argv exactly as
    the no-kwargs case does."""
    directive = build_review_brightline_gate_directive(
        "sess-abc123", chain_tip_sha="deadbeef", session_start_sha="cafef00d"
    )
    assert directive["args"] == ["--session-id", "sess-abc123"]


def test_prior_trail_record_floors_the_range_ac1():
    """AC1 — a session with a prior review-trail record is invoked over a
    range floored at the last-reviewed sha, not the session's start."""
    directive = build_review_brightline_gate_directive(
        "sess-abc123",
        trail_records=[{"sha_range_head": "prior00sha"}],
        chain_tip_sha="tip0000sha",
        is_ancestor=lambda head, tip: True,
        session_start_sha="start00sha",
    )
    assert directive["args"] == ["--session-id", "sess-abc123", "prior00sha..tip0000sha"]


def test_reproduces_the_live_second_close_re_measures_the_first_failure_ac5():
    """AC5 — two trail records in one session; the second close's directive
    must scope to the commits AFTER the first close, i.e. floor at the
    SECOND (most recent qualifying) record's head, never the session start
    and never the first record's head. This is the exact scenario the
    plan's Problem section observed live (a second close re-measuring the
    first close's already-reviewed diff) and must FAIL against pre-fix
    code, which ignores trail_records and always emits the unfloored
    two-element argv."""
    trail_records = [
        {"sha_range_head": "first0closehead"},
        {"sha_range_head": "second0closehead"},
    ]
    directive = build_review_brightline_gate_directive(
        "sess-644e4f3b",
        trail_records=trail_records,
        chain_tip_sha="chaintip",
        is_ancestor=lambda head, tip: True,
        session_start_sha="sessionstart",
    )
    assert directive["args"] == [
        "--session-id",
        "sess-644e4f3b",
        "second0closehead..chaintip",
    ]
    # Never the un-floored default (the pre-fix defect), never the first
    # close's own head, and never the session start.
    assert directive["args"] != ["--session-id", "sess-644e4f3b"]
    assert "first0closehead" not in directive["args"][-1]
    assert "sessionstart" not in directive["args"][-1]


def test_floor_computation_delegates_to_resolve_mid_chain_review_scope_not_reimplemented():
    """The builder must produce the SAME floor `resolve_mid_chain_review_scope`
    itself resolves for the identical inputs — pinning that the builder
    delegates rather than reimplementing the resolution algorithm (the
    dispatch brief's explicit "do not reimplement it" instruction)."""
    trail_records = [{"sha_range_head": "r1"}, {"sha_range_head": "r2"}]
    is_ancestor = lambda head, tip: head in ("r1", "r2")
    expected_floor = resolve_mid_chain_review_scope(trail_records, "tip", is_ancestor, "start")
    directive = build_review_brightline_gate_directive(
        "sess-x",
        trail_records=trail_records,
        chain_tip_sha="tip",
        is_ancestor=is_ancestor,
        session_start_sha="start",
    )
    assert directive["args"][-1] == f"{expected_floor}..tip"


def test_docstring_states_the_new_range_scoping_ac6():
    """AC6 — the docstring must state the new scoping rather than staying
    silent on the range (the pre-fix docstring argued only for
    `--session-id`'s mandatoriness and said nothing about a range floor)."""
    doc = build_review_brightline_gate_directive.__doc__ or ""
    assert "range" in doc.lower()
    assert "floor" in doc.lower()
    assert "resolve_mid_chain_review_scope" in doc


def test_session_id_never_dropped_even_when_a_floor_is_supplied():
    """Anti-scope — `--session-id` is additive-never-replaced: the floor
    bounds WHERE to look, the trailer still decides WHAT counts."""
    directive = build_review_brightline_gate_directive(
        "sess-abc123",
        trail_records=[{"sha_range_head": "prior00sha"}],
        chain_tip_sha="tip0000sha",
        is_ancestor=lambda head, tip: True,
        session_start_sha="start00sha",
    )
    assert directive["args"][0] == "--session-id"
    assert directive["args"][1] == "sess-abc123"


# ---------------------------------------------------------------------------
# AC4 — composition with `aff5b6efd` (the session-aware floor retry inside
# `coordinator_core.ops.review_brightline_gate`) proven by RUNNING the real
# gate over the directive's emitted argv, not by reasoning about it. Two
# legs: (1) a caller-supplied floor that yields zero trailer matches must
# still reach the gate's own session-aware floor retry and recover, and (2)
# a genuinely-empty session (no commits anywhere) must still resolve
# `VERDICT=indeterminate`.
# ---------------------------------------------------------------------------

import contextlib

from coordinator_core.ops import review_brightline_gate

import pytest

# Declared, not excused: this file spawns a real process (git/python) because
# the property under test is that binary's own behaviour, which no fixture
# stands in for. The spawn ratchet's `_BASELINE` is shrink-only pre-existing
# residue and is explicitly not the route for a new file --
# coordinator_core/tests/test_no_new_spawning_tests.py Rule 2.
pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
]


def _commit(root: Path, filename: str, content: str, message: str) -> str:
    (root / filename).write_text(content, encoding="utf-8")
    _run_git(["add", filename], str(root))
    git_setup.run(
        ["git", "commit", "-q", "-m", message],
        cwd=str(root),
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_AUTHOR_DATE": _PRE_SESSION_COMMIT_DATE, "GIT_COMMITTER_DATE": _PRE_SESSION_COMMIT_DATE},
        **_NO_CONSOLE,
    )
    out = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(root), check=True, capture_output=True, text=True, **_NO_CONSOLE
    )
    return out.stdout.strip()


@contextlib.contextmanager
def _chdir(path: Path):
    prior = os.getcwd()
    os.chdir(str(path))
    try:
        yield
    finally:
        os.chdir(prior)


def test_ac4_zero_trailer_match_floor_still_reaches_the_session_aware_floor_retry(tmp_path, capsys):
    _init_git_repo(tmp_path)
    c1 = _commit(tmp_path, "b.py", "b = 1\n", "session commit\n\nSession-Id: sess-retry\n")
    c2 = _commit(tmp_path, "c.py", "c = 1\n", "unrelated noise commit")
    c3 = _commit(tmp_path, "d.py", "d = 1\n", "more unrelated noise")

    # Caller-supplied floor deliberately excludes c1 (the only commit
    # carrying the trailer) -- the directive's own range yields zero
    # trailer matches, so the real gate must fall through to its own
    # unbounded session-aware floor retry to recover c1.
    directive = build_review_brightline_gate_directive(
        "sess-retry",
        trail_records=[{"sha_range_head": c2}],
        chain_tip_sha=c3,
        is_ancestor=lambda head, tip: True,
        session_start_sha=c2,
    )
    assert directive["args"] == ["--session-id", "sess-retry", f"{c2}..{c3}"]

    with _chdir(tmp_path):
        rc = review_brightline_gate.main(directive["args"])
    out = capsys.readouterr()
    assert rc == 0
    assert "recovered via session-aware floor" in out.err
    assert "VERDICT=" in out.out
    # NOT `VERDICT=indeterminate not in out` any more. That assertion was
    # written before the untrailered-commit census (2026-08-30) landed in
    # `review_brightline_gate`: a `single-reviewer-ok` over a range carrying
    # commits with no `Session-Id` trailer is now demoted to `indeterminate`,
    # because incomplete attribution can only hide work and a permissive
    # verdict must not be issued over a range the gate could not fully
    # attribute. This fixture's noise commits are deliberately untrailered, so
    # the retry range contains exactly what that census refuses on, and the
    # test was red at HEAD against a guard that is behaving correctly.
    #
    # What this test is FOR is the retry composition, and that is what is
    # pinned now: the gate fell through to the session-aware floor, recovered
    # the trailer-tagged commit, and REPORTED ON THE RETRY RANGE rather than
    # the caller's empty one. The verdict that range then earns belongs to the
    # census rule, not to this test.
    assert f"range={c1}^..HEAD" in out.out
    assert "filtered_to=1" in out.out


def test_ac4_genuinely_empty_session_still_resolves_indeterminate(tmp_path, capsys):
    _init_git_repo(tmp_path)
    c1 = _commit(tmp_path, "b.py", "b = 1\n", "session commit\n\nSession-Id: sess-real\n")

    directive = build_review_brightline_gate_directive(
        "sess-nothing-here",
        trail_records=[{"sha_range_head": c1}],
        chain_tip_sha=c1,
        is_ancestor=lambda head, tip: True,
        session_start_sha=c1,
    )

    with _chdir(tmp_path):
        rc = review_brightline_gate.main(directive["args"])
    out = capsys.readouterr()
    assert rc == 0
    assert "VERDICT=indeterminate" in out.out


# ---------------------------------------------------------------------------
# bug-backlog 2026-08-14-review-scale-uncommitted-leg-attributes-peer-work:
# `_measure_session_review_scale_inputs`'s DEFAULT `uncommitted_paths=None`
# derivation (never exercised above — every prior test in this file passes
# `uncommitted_paths` explicitly) chains `classify_session_authored_files`
# with `resolve_known_concurrent_paths` exactly as `brief()` does in
# production. `resolve_known_concurrent_paths`'s peer-exclusion set is built
# ONLY from (1) a peer's `state/subagent-share/<sid>/` claim surface and (2)
# paths touched by that peer's own LANDED commits — it has no visibility
# into a peer's untracked, not-yet-committed working file that sits outside
# its claim surface and whose owning session has not yet registered a claim
# dir under `coordinator-sessions/`. `classify_session_authored_files`
# predicate (b) ("untracked, mtime after session start, not a known-
# concurrent path") then affirmatively misattributes that file to THIS
# session — an absence-of-a-peer-claim inference, not a positive authorship
# signal, on a 50-70-concurrent-session shared worktree where a peer's claim
# frequently has not landed yet when this session measures.
#
# No positive authorship signal for an untracked, unclaimed peer file exists
# anywhere in this codebase today (confirmed: `resolve_known_concurrent_
# paths`'s only two producers are the claim-dir hub and commit-trailer
# attribution, both point-in-time and both silent on a peer's still-private
# working file) — so this is pinned as an OPEN reproduction, not a fixed
# regression guard. See state/bug-backlog/2026-08-14-review-scale-
# uncommitted-leg-attributes-peer-work.yaml.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# `commit_slices_out` -- the per-commit slice side channel `brief()` emits at
# `gates.review_scale.commit_slices` (A, docs/plans/2026-08-08-the-engine-
# asks-for-facts-it-already-holds.md C-followup). Direct coverage of
# `_measure_session_review_scale_inputs`'s side channel, plus the `--format=
# %H` non-regression and the single-spawn claim. brief()-level coverage of
# the presence/absence-of-key contract lives in test_workstream_complete.py.
# ---------------------------------------------------------------------------


def test_commit_slices_out_shape_and_ordering_two_commits(tmp_path):
    """(1) One slice per session-owned commit, oldest-first, `sha_range` in
    `<sha>~1..<sha>` form, `diff_loc` matching that commit's OWN noise-
    excluded LOC -- not the running total across commits."""
    _init_git_repo(tmp_path)
    session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

    (tmp_path / "b.py").write_text("x = 1\n", encoding="utf-8")
    _run_git(["add", "b.py"], str(tmp_path))
    _commit_as(tmp_path, "first session commit", _SESSION_ID)
    c1 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), check=True, capture_output=True, text=True, **_NO_CONSOLE
    ).stdout.strip()

    (tmp_path / "c.py").write_text("y = 1\ny2 = 2\ny3 = 3\n", encoding="utf-8")
    _run_git(["add", "c.py"], str(tmp_path))
    _commit_as(tmp_path, "second session commit", _SESSION_ID)
    c2 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), check=True, capture_output=True, text=True, **_NO_CONSOLE
    ).stdout.strip()

    slices: list = []
    result = _measure(tmp_path, _SESSION_ID, [], slices)
    assert result[2] == 2  # commit_count

    assert [s["sha"] for s in slices] == [c1, c2]
    assert slices[0]["sha_range"] == f"{c1}~1..{c1}"
    assert slices[1]["sha_range"] == f"{c2}~1..{c2}"
    assert slices[0]["diff_loc"] == 1
    assert slices[1]["diff_loc"] == 3


def test_commit_slices_out_excludes_interleaved_foreign_commit(tmp_path):
    """(2) The load-bearing property: on a shared `work/{machine}/{date}`
    branch a FOREIGN commit interleaved between two session-owned commits
    must produce slices naming only the session's own shas -- and no
    emitted `sha_range` may span the foreign commit. A per-RANGE producer
    (`first_own..last_own`) would silently include the foreign commit's own
    diff; this pins that the producer is per-commit instead."""
    _init_git_repo(tmp_path)
    session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

    (tmp_path / "mine1.py").write_text("m1 = 1\n", encoding="utf-8")
    _run_git(["add", "mine1.py"], str(tmp_path))
    _commit_as(tmp_path, "my first commit", _SESSION_ID)
    mine1 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), check=True, capture_output=True, text=True, **_NO_CONSOLE
    ).stdout.strip()

    (tmp_path / "foreign.py").write_text("\n".join(f"f{i} = {i}" for i in range(20)) + "\n", encoding="utf-8")
    _run_git(["add", "foreign.py"], str(tmp_path))
    _commit_as(tmp_path, "a peer's own commit", _PEER_SESSION_ID)
    foreign = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), check=True, capture_output=True, text=True, **_NO_CONSOLE
    ).stdout.strip()

    (tmp_path / "mine2.py").write_text("m2 = 1\nm2b = 2\n", encoding="utf-8")
    _run_git(["add", "mine2.py"], str(tmp_path))
    _commit_as(tmp_path, "my second commit", _SESSION_ID)
    mine2 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), check=True, capture_output=True, text=True, **_NO_CONSOLE
    ).stdout.strip()

    slices: list = []
    result = _measure(tmp_path, _SESSION_ID, [], slices)
    assert result[2] == 2  # commit_count -- the foreign commit is not this session's

    shas_seen = {s["sha"] for s in slices}
    assert shas_seen == {mine1, mine2}
    assert foreign not in shas_seen

    for _slice in slices:
        assert foreign not in _slice["sha_range"]

    assert slices[0]["sha"] == mine1
    assert slices[0]["diff_loc"] == 1
    assert slices[1]["sha"] == mine2
    assert slices[1]["diff_loc"] == 2


def test_commit_slices_out_carries_reviewable_surface_count(tmp_path):
    """Item 36 (IBMDT-C13): each slice's own `reviewable_surface_count` is
    the noise/prose/ceremony-exhaust-filtered surface count for THAT
    commit alone -- a code commit resolves >0, a commit touching only
    `state/` bookkeeping paths (ceremony-exhaust, per `_is_ceremony_
    exhaust_path`) resolves exactly 0, mirroring `diff_loc`'s own per-commit
    (not running-total) contract."""
    _init_git_repo(tmp_path)
    session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

    (tmp_path / "engine.py").write_text("x = 1\n", encoding="utf-8")
    _run_git(["add", "engine.py"], str(tmp_path))
    _commit_as(tmp_path, "code commit", _SESSION_ID)
    code_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), check=True, capture_output=True, text=True, **_NO_CONSOLE
    ).stdout.strip()

    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "tasks").mkdir()
    (tmp_path / "state" / "tasks" / "t1.md").write_text("task\n" * 10, encoding="utf-8")
    _run_git(["add", "-A"], str(tmp_path))
    _commit_as(tmp_path, "bookkeeping commit one", _SESSION_ID)
    bk1 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), check=True, capture_output=True, text=True, **_NO_CONSOLE
    ).stdout.strip()

    (tmp_path / "state" / "tasks" / "t2.md").write_text("task2\n" * 10, encoding="utf-8")
    _run_git(["add", "-A"], str(tmp_path))
    _commit_as(tmp_path, "bookkeeping commit two", _SESSION_ID)
    bk2 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(tmp_path), check=True, capture_output=True, text=True, **_NO_CONSOLE
    ).stdout.strip()

    slices: list = []
    result = _measure(tmp_path, _SESSION_ID, [], slices)
    assert result[2] == 3  # commit_count: one code commit, two bookkeeping

    by_sha = {s["sha"]: s for s in slices}
    assert by_sha[code_sha]["reviewable_surface_count"] > 0
    assert by_sha[bk1]["reviewable_surface_count"] == 0
    assert by_sha[bk2]["reviewable_surface_count"] == 0


def test_commit_slices_out_untouched_when_shas_unresolvable():
    """(3, producer half) When `_session_owned_shas` cannot resolve (no
    `session_id`), `commit_slices_out` is left EMPTY, never populated with a
    guessed entry -- a caller must read the four-tuple's `commit_count is
    None` to distinguish "unresolvable" from "resolved, zero commits", not
    an empty list on its own (both leave the list empty)."""
    slices: list = [{"sentinel": "must not be cleared or appended past"}]
    result = _measure(Path("."), "", [], slices)
    assert result == (None, None, None, None)
    # Untouched: the pre-seeded sentinel is neither cleared nor added to.
    assert slices == [{"sentinel": "must not be cleared or appended past"}]


def test_commit_slices_out_empty_list_on_resolved_zero_commits(tmp_path):
    """A resolved measurement with zero owned commits leaves `commit_slices_
    out` as an empty list -- a real, honest answer, distinguishable from the
    unresolvable case only via the four-tuple's `commit_count == 0`
    (never `None`)."""
    _init_git_repo(tmp_path)
    slices: list = []
    result = _measure(tmp_path, _SESSION_ID, [], slices)
    assert result == (0, 0, 0, 0)
    assert slices == []


def test_format_h_change_is_non_regressive_and_still_one_spawn(tmp_path, monkeypatch):
    """(5) Reading the slices as a side output must not alter
    `gross_loc`/`code_loc`/`commit_count`/`surface_count`, and the committed
    leg spawns nothing through `_run_git_read_only` (the window was read
    once, by the history reader)."""
    _init_git_repo(tmp_path)

    (tmp_path / "b.py").write_text("x = 1\n", encoding="utf-8")
    _run_git(["add", "b.py"], str(tmp_path))
    _commit_as(tmp_path, "first session commit", _SESSION_ID)
    (tmp_path / "c.py").write_text("y = 1\ny2 = 2\n", encoding="utf-8")
    _run_git(["add", "c.py"], str(tmp_path))
    _commit_as(tmp_path, "second session commit", _SESSION_ID)

    git_calls = []
    real_run_git_read_only = wsc._run_git_read_only

    def _counting(args, cwd, stdin_text=None):
        git_calls.append(args)
        return real_run_git_read_only(args, cwd, stdin_text)

    monkeypatch.setattr(wsc, "_run_git_read_only", _counting)

    without_side_channel = _measure(tmp_path, _SESSION_ID, [])
    assert git_calls == []

    slices: list = []
    with_side_channel = _measure(tmp_path, _SESSION_ID, [], slices)

    assert with_side_channel == without_side_channel
    assert with_side_channel == (3, 3, 2, 1)
    assert len(slices) == 2


def test_measure_session_review_scale_inputs_excludes_touch_claimed_peer_dirty_file():
    """A peer's untracked, uncommitted file — created after THIS session's
    `session_start_time`, with no landed commit naming it — is excluded
    from this session's own `gross_loc`/`code_loc`/`surface_count` once it
    carries a live TOUCH-claim in the peer's own touch-record, the shape a
    real Edit/Write-tool write leaves via the PostToolUse hook
    (`hooks.track_touched_files`) — `resolve_known_concurrent_paths`'s
    third producer (`_peer_touch_claimed_paths`). Exercises the SAME code
    path `brief()` uses in production (unlike every other test in this
    file, which passes `uncommitted_paths` explicitly and so never reaches
    `classify_session_authored_files`/`resolve_known_concurrent_paths` at
    all)."""
    with managed_temp_dir("directives-review-scale-") as root:
        _init_git_repo(root)
        session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

        # This session's own genuine work: one small tracked commit.
        (root / "mine.py").write_text("m = 1\n", encoding="utf-8")
        _run_git(["add", "mine.py"], str(root))
        _commit_as(root, "my commit", _SESSION_ID)

        # A peer session's own in-progress work: an untracked file, mtime
        # necessarily after session_start_time (just written), with no
        # commit naming it — but a live PostToolUse-hook-shaped touch-claim,
        # the positive authorship signal a peer's Edit/Write write leaves.
        peer_lines = "\n".join(f"p{i} = {i}" for i in range(30)) + "\n"
        (root / "peer_unclaimed.py").write_text(peer_lines, encoding="utf-8")
        _session_core.init(_PEER_SESSION_ID, cwd=str(root))
        _session_scope.touch(_PEER_SESSION_ID, "peer_unclaimed.py", cwd=str(root))

        gross_loc, code_loc, commit_count, surface_count = _measure(
            root, _SESSION_ID, _session_authored_paths(root, session_start_time)
        )

        assert commit_count == 1
        assert gross_loc == 1
        assert code_loc == 1
        assert surface_count == 1


def test_measure_session_review_scale_inputs_still_misattributes_untouch_claimed_peer_dirty_file():
    """Documents the residual gap `resolve_known_concurrent_paths`'s own
    `_peer_touch_claimed_paths` producer does NOT close: a peer's
    untracked file written with no touch-claim at all (a Bash-authored
    write, never reconciled onto a live session until that peer's own
    commit-time pass) carries no positive authorship signal and is still
    swept into this session's own measurement. Guards against silently
    regressing this residual into a falsely-reported "closed" state."""
    with managed_temp_dir("directives-review-scale-") as root:
        _init_git_repo(root)
        session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

        (root / "mine.py").write_text("m = 1\n", encoding="utf-8")
        _run_git(["add", "mine.py"], str(root))
        _commit_as(root, "my commit", _SESSION_ID)

        peer_lines = "\n".join(f"p{i} = {i}" for i in range(30)) + "\n"
        (root / "peer_unclaimed.py").write_text(peer_lines, encoding="utf-8")

        gross_loc, code_loc, commit_count, surface_count = _measure(
            root, _SESSION_ID, _session_authored_paths(root, session_start_time)
        )

        assert commit_count == 1
        assert gross_loc == 31
        assert code_loc == 31
        assert surface_count == 1




# ---------------------------------------------------------------------------
# 2026-08-20 — the doc-only close stops routing through a PM waiver.
# Source: cross-repo/inbox/2026-08-20-example-retrieval-repo-em-review-gate-doc-only-em-
# discretion.md (example-retrieval-repo-em, PM-endorsed). The reported defect: one
# `workstream-complete-assemble` invocation produced two contradictory
# verdicts over the same 16 commits — `review-brightline-gate` printed
# `loc=0 VERDICT=single-reviewer-ok` (prose filtered out) while
# `gates.review_scale` returned `partition_mandatory: true` off
# `code_loc=2599`, where all 2,599 lines were markdown. `wsc-tail` then
# refused, leaving a PM waiver as the only legal exit for a session with no
# code in it.


def test_code_loc_excludes_prose_bearing_rows():
    """`code_loc` must not count markdown/YAML — the counter is named for
    code and the sibling brightline oracle already excludes prose. The two
    disagreeing inside one brief was the reported bug."""
    numstat = "\n".join(
        (
            "2342\t0\tstate/research/lane-findings.md",
            "104\t0\tstate/decisions/DR-999.md",
            "12\t0\tconfig/settings.yaml",
        )
    )
    assert wsc._accumulate_code_loc_numstat(numstat) == 0

    # A code row in the same diff still counts, undiminished.
    with_code = numstat + "\n40\t0\tcoordinator_core/ops/thing.py"
    assert wsc._accumulate_code_loc_numstat(with_code) == 40


def test_doc_only_session_resolves_to_em_discretion_not_mandatory_partition():
    """The memo's acceptance test: a doc-only close with a large prose diff
    and a commit count well past the brightline resolves to row 1 (no
    review mandated, EM discretion) instead of `partition_mandatory`."""
    decision = decide_review_scale(
        gross_loc=2599,
        code_loc=0,
        commit_count=16,
        surface_count=1,
        executor_dispatched=False,
        shared_schema_touched=False,
        chain_disposition="single-session",
        zero_diff_commit_count=9,
    )
    assert decision.row == 1
    assert decision.scale == "none"
    assert decision.partition_mandatory is False


def test_resolved_zero_code_loc_suppresses_the_commit_and_surface_proxies():
    """Commit count and surface count are proxies for accumulated CODE
    risk. With a resolved `code_loc == 0` neither may mandate a partition
    on its own."""
    decision = decide_review_scale(
        gross_loc=4000,
        code_loc=0,
        commit_count=40,
        surface_count=9,
        executor_dispatched=False,
        shared_schema_touched=False,
        chain_disposition="single-session",
    )
    assert decision.partition_mandatory is False
    assert decision.row == 1


def test_unresolved_code_loc_is_not_read_as_zero():
    """NEGATIVE-SPEC: `None` means unresolvable, never zero. Treating it as
    zero would fail toward LESS review — the exact direction every other
    guard in this module is built to refuse."""
    decision = decide_review_scale(
        gross_loc=None,
        code_loc=None,
        commit_count=16,
        surface_count=1,
        executor_dispatched=None,
        shared_schema_touched=None,
        chain_disposition="single-session",
    )
    assert decision.partition_mandatory is True
    assert decision.row == 4


def test_brightline_stays_armed_for_any_session_carrying_code():
    """Memo item 4: nothing here relaxes the gate for code. A session with
    real code still trips row 4 on the commit arm, zero-diff scaffolds and
    all."""
    decision = decide_review_scale(
        gross_loc=120,
        code_loc=120,
        commit_count=16,
        surface_count=1,
        executor_dispatched=False,
        shared_schema_touched=False,
        chain_disposition="single-session",
        zero_diff_commit_count=9,
    )
    assert decision.row == 4
    assert decision.partition_mandatory is True


def test_zero_diff_commits_do_not_count_toward_the_commit_brightline():
    """Memo item 3: `baton-assemble apply` scaffolds land at `diff_loc: 0`
    and carry no review risk, so they must not push a session past the
    commit threshold. `commit_count` itself stays the honest count — only
    what the threshold READS is narrowed."""
    kwargs = dict(
        gross_loc=60,
        code_loc=60,
        surface_count=1,
        executor_dispatched=False,
        shared_schema_touched=False,
        chain_disposition="single-session",
    )
    # 6 commits, 5 of them zero-diff -> 1 code-bearing commit, under the bar.
    relieved = decide_review_scale(commit_count=6, zero_diff_commit_count=5, **kwargs)
    assert relieved.partition_mandatory is False

    # Same commit count, none of them empty -> still trips.
    tripped = decide_review_scale(commit_count=6, zero_diff_commit_count=0, **kwargs)
    assert tripped.row == 4
    assert tripped.partition_mandatory is True

    # Absent (the pre-existing caller) is a no-op, never read as "all zero".
    unsupplied = decide_review_scale(commit_count=6, **kwargs)
    assert unsupplied == tripped


# ---------------------------------------------------------------------------
# The surface arm reads the same reviewability predicate as `code_loc`
# (2026-08-29, coordinator-content-repo-9d live report: a close whose whole reviewable
# delta was a 22-line prose fix was forced into a partitioned review).
# `_accumulate_numstat` folded EVERY numstat row's path into `surfaces`
# while `_accumulate_code_loc_numstat`, over the same `git show` text in
# the same function, excluded noise and prose — two row-4 arms derived
# from one measurement under two disagreeing definitions of "reviewable".
# ---------------------------------------------------------------------------


def test_measure_surface_count_excludes_prose_and_ceremony_bookkeeping(tmp_path):
    """Ceremony exhaust (a handoff stamp, a YAML status flip, a flight
    recorder) contributes to `gross_loc` but not to `surface_count`.

    Every close writes these, so counting them as review surfaces inflated
    the arm at EVERY close — the failure mode that trains a session to read
    a mandatory gate as noise.
    """
    _init_git_repo(tmp_path)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "handoffs").mkdir()
    (tmp_path / "engine.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "state" / "handoffs" / "h.md").write_text("shipped\n" * 40, encoding="utf-8")
    (tmp_path / "cascade.yaml").write_text("status: terminal\n" * 10, encoding="utf-8")
    _run_git(["add", "-A"], str(tmp_path))
    _commit_as(tmp_path, "code plus ceremony exhaust", _SESSION_ID)
    session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

    gross_loc, code_loc, commit_count, surface_count = _measure(tmp_path, _SESSION_ID, [])

    assert commit_count == 1
    # The prose rows are still in the raw sum — `gross_loc`'s contract is
    # unfiltered, and this pin is what keeps the fix on the surface arm only.
    assert gross_loc is not None and gross_loc > 50
    # One reviewable surface: `engine.py`. `state/handoffs/h.md` is noise
    # AND prose; `cascade.yaml` is prose.
    assert surface_count == 1
    assert code_loc == 2


def test_ceremony_only_close_resolves_zero_surfaces(tmp_path):
    """A close carrying nothing but bookkeeping resolves `surface_count`
    to an honest 0 — resolved-and-empty, never `None`, which would read as
    unresolvable and block the row instead of clearing it."""
    _init_git_repo(tmp_path)
    (tmp_path / "notes.md").write_text("prose\n" * 30, encoding="utf-8")
    (tmp_path / "sizing.yaml").write_text("size: s\n" * 5, encoding="utf-8")
    _run_git(["add", "-A"], str(tmp_path))
    _commit_as(tmp_path, "bookkeeping only", _SESSION_ID)
    session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

    gross_loc, code_loc, commit_count, surface_count = _measure(tmp_path, _SESSION_ID, [])

    assert surface_count == 0
    assert code_loc == 0
    assert gross_loc is not None and gross_loc > 0

    decision = decide_review_scale(
        gross_loc=gross_loc,
        code_loc=code_loc,
        commit_count=commit_count,
        surface_count=surface_count,
        executor_dispatched=False,
        shared_schema_touched=False,
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.partition_mandatory is False


def test_untracked_prose_contributes_loc_but_not_a_surface(tmp_path):
    """The untracked leg gets the same treatment as the committed one — it
    had its own `code_loc` filter already and added the surface anyway."""
    _init_git_repo(tmp_path)
    (tmp_path / "handoff.md").write_text("x\n" * 20, encoding="utf-8")
    session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

    gross_loc, code_loc, _commit_count, surface_count = _measure(tmp_path, _SESSION_ID, ["handoff.md"])

    assert gross_loc == 20
    assert code_loc == 0
    assert surface_count == 0


def test_code_bearing_close_still_counts_its_own_surfaces(tmp_path):
    """The arm stays armed: prose exclusion never suppresses a surface a
    reviewer actually has to read."""
    _init_git_repo(tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "one.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "two.ts").write_text("const a = 1;\n", encoding="utf-8")
    (tmp_path / "conf.json").write_text('{"a": 1}\n', encoding="utf-8")
    (tmp_path / "tests" / "test_one.py").write_text("assert True\n", encoding="utf-8")
    (tmp_path / "doc.md").write_text("prose\n", encoding="utf-8")
    _run_git(["add", "-A"], str(tmp_path))
    _commit_as(tmp_path, "four real surfaces plus prose", _SESSION_ID)
    session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

    _gross_loc, _code_loc, _commit_count, surface_count = _measure(tmp_path, _SESSION_ID, [])

    # python, js, config, test — the `doctrine` bucket is gone, the four
    # code-bearing ones are not.
    assert surface_count == 4


def test_json_ceremony_receipt_is_not_reviewable_code(tmp_path):
    """The residue prose exclusion could not reach: a ceremony receipt
    written as `.json` is neither noise nor prose, so it landed in
    `code_loc` as reviewable code — and one non-zero `code_loc` defeats the
    `code_loc == 0` suppressor that would otherwise clear the commit- and
    surface-count proxy arms. One receipt was enough to force a partition
    onto a close whose whole reviewable delta was prose."""
    _init_git_repo(tmp_path)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "tasks").mkdir()
    (tmp_path / "state" / "tasks" / "run-report.json").write_text(
        '{"ok": true}\n' * 12, encoding="utf-8"
    )
    (tmp_path / "prose.md").write_text("a 22-line fix\n" * 22, encoding="utf-8")
    _run_git(["add", "-A"], str(tmp_path))
    _commit_as(tmp_path, "prose fix plus a json receipt", _SESSION_ID)
    session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

    gross_loc, code_loc, commit_count, surface_count = _measure(tmp_path, _SESSION_ID, [])

    assert gross_loc is not None and gross_loc > 30
    assert code_loc == 0
    assert surface_count == 0

    decision = decide_review_scale(
        gross_loc=gross_loc,
        code_loc=code_loc,
        commit_count=commit_count,
        surface_count=surface_count,
        executor_dispatched=False,
        shared_schema_touched=False,
        chain_disposition=_SINGLE_SESSION,
    )
    assert decision.partition_mandatory is False


def test_session_authored_directories_stay_reviewable(tmp_path):
    """The predicate's fail-safe direction. `state/audits/` and
    `state/dispatch-briefs/` are session-AUTHORED work product, not
    ceremony exhaust — excluding them would suppress genuine review
    obligation, the one direction this must never fail in."""
    _init_git_repo(tmp_path)
    for sub in ("audits", "dispatch-briefs"):
        (tmp_path / "state" / sub).mkdir(parents=True)
        (tmp_path / "state" / sub / "note.json").write_text('{"a": 1}\n', encoding="utf-8")
    _run_git(["add", "-A"], str(tmp_path))
    _commit_as(tmp_path, "authored work product", _SESSION_ID)
    session_start_time = datetime.now(timezone.utc) - timedelta(minutes=5)

    _gross_loc, code_loc, _commit_count, surface_count = _measure(tmp_path, _SESSION_ID, [])

    assert code_loc > 0
    assert surface_count == 1
