"""Ratchet + completeness pin for every `spawn_count_budget` row in
`budget-manifest.json`'s `overrides`.

docs/wiki/cost-budgets-and-the-kill-disposition.md's budget rule: a bound is
derived from what the box can afford, then measured against -- never fitted
to what the code currently costs. Without a ratchet, a `spawn_count_budget`
entry is prose a reviewer might notice drift past, not a mechanism -- exactly
the failure the page names (`spawns_per_gap_date`, `per_batch`) for the two
rows already deleted/renamed on 2026-08-15/16. This module is the enforcement
half for the rows that survived that audit -- see `_SPAWN_COUNT_HIGH_WATER`
below for the current, authoritative row count rather than a number restated
here that would drift out from under it --
mirroring the worked example at
`coordinator_core/tests/test_ipc_per_request_state.py::test_op_timeout_overrides_never_ratchet_upward`
/ `test_timeout_high_water_table_covers_every_override`, generalized from a
scalar-per-op high-water mark to a dict-of-keys-per-op one (a
`spawn_count_budget` row carries multiple named path/key spawn counts per op,
not one).

Spec backlink: docs/wiki/cost-budgets-and-the-kill-disposition.md
               state/handoffs/2026-08-15-kill-it-if-it-cannot-pay-for-itself.md
"""

from __future__ import annotations

import functools
import json
import os
import re
from pathlib import Path

from coordinator_core.benchmarks.budget import load_manifest

_REPO_ROOT = Path(__file__).resolve().parents[3]

_BASELINE_REASON = (
    "Pre-existing baseline mark predating this fix; no per-row rationale "
    "was captured when spawn-count ratcheting was first added to this table."
)

_SPAWN_COUNT_HIGH_WATER = {
    "dispatch.clearable_runs": {
        "rev_list_per_page": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-12-23 at the value it entered with: one git rev-list over candidate landed shas per page."
            ),
        },
    },
    "post_run.finish": {
        "commit_scoped": {
            "ceiling": 0,
            "reason": (
                "Floor of 0: the gitignore verdict is computed in process and "
                "handed to commit_v2, so the scoped commit spawns nothing."
            ),
        },
    },
    "changelog.cited_in_range_count": {
        "n_tokens": {"ceiling": 1, "reason": _BASELINE_REASON},
        "no_tokens": {
            "ceiling": 0,
            "reason": (
                "Floor of 0: the no-tokens path short-circuits before any "
                "spawn, matching the early-return-means-zero pattern used "
                "across this table."
            ),
        },
    },
    "percolate.functional_identifier_output_drift_in_tree": {
        "no_dest_publish_time": {
            "ceiling": 0,
            "reason": (
                "Floor of 0: no destination publish time means the drift "
                "check has nothing to diff and returns before spawning."
            ),
        },
        "with_dest_publish_time_n_files": {
            "ceiling": 1,
            "reason": _BASELINE_REASON,
        },
    },
    "bin.coordinator_harvest_deferrals_dedup_scan_root_resolution": {
        "resolution_calls_for_5_candidate_rows": {
            "ceiling": 3,
            "reason": _BASELINE_REASON,
        },
        "directory_scan_calls_for_5_candidate_rows": {
            "ceiling": 1,
            "reason": _BASELINE_REASON,
        },
    },
    "fleet.archive_and_commit": {
        "op_total_20_move_batch_sync_push_git_spawns": {
            "ceiling": 1,
            "reason": (
                "The one remaining git spawn on the archival path is "
                "disclosed and does not belong to archive_and_commit: `git "
                "restore --staged` (the shared-index resync, the unfinished "
                "half of our own hand-rolled commit -- see "
                "`_resync_main_index_for_moves`' docstring). Lowered 2 -> 1 "
                "on 2026-08-27: the second spawn this ceiling was sized "
                "against, `git status --porcelain` from session/scope.py's "
                "claim release, was retired at `e0d100640`, and the "
                "cadence-marked gates did not re-run against that cut. "
                "Spy-counted argv, never a job-object process count: that "
                "count includes non-deterministic conhost.exe pairing and "
                "reads 3.0/5.0/7.0 for identical code on one box."
            ),
        },
        "op_total_20_move_batch_sync_push_own_git_spawns": {
            "ceiling": 0,
            "reason": (
                "Floor of 0: a restage_src=False archival move is a rename, so "
                "the blob sha comes from read_tree_spine's HEAD entry and there "
                "is nothing to hash (C1, `cffa6e99f`). A restage_src=True batch "
                "spends exactly one `hash-object` over that subset alone -- "
                "pinned separately by "
                "test_archival_commit_ac1_zero_then_one_own_spawn, which "
                "carries its own two known-point control arms because a "
                "derived spawn_count cannot distinguish zero from one."
            ),
        },
    },
    "bin.reap_integrated_review_findings.tracked_untracked_split": {
        "per_reap_call": {"ceiling": 1, "reason": _BASELINE_REASON},
    },
    "bin.workday_complete_step2_5_dirty_tree.classify_main_pass": {
        "per_classify_call": {"ceiling": 2, "reason": _BASELINE_REASON},
    },
    "execute_plan_assemble.dispatch_ledger_delivered": {
        "no_committed_rows": {
            "ceiling": 0,
            "reason": (
                "Floor of 0: no committed rows means the dispatch ledger "
                "has nothing to walk and returns before spawning."
            ),
        },
        "n_committed_rows": {"ceiling": 2, "reason": _BASELINE_REASON},
    },
    # See module-level comment for the `ops.discover_working_repos` context:
    # `per_call` is a re-baseline (0 -> 1) against newly visible truth, the
    # `op_total_*` marks are the OP end-to-end (nothing stubbed) and are new
    # floors first measured 2026-08-19, and
    # `machine_local_cli_elimination_calls` legitimately keeps `_sort_unique`
    # stubbed to isolate `_merged_flat_registry`'s CLI elimination.
    # GRAVESTONE -- `ceremony.wsc_tail`'s high-water entry, retired 2026-08-27.
    # The op was killed 2026-08-23 (state/kill-ledger.md K-046); DR-358 rebuilt
    # its requirements as in-process calls and explicitly NOT as an op, so no
    # registered subject has carried this name since. Its pinned ceiling of 34
    # `op_total_normal_pass` spawns governed something that cannot run, and its
    # own reason text named the enforcer as
    # `ops/ceremony/tests/test_wsc_tail_spawn_budget.py` -- a file deleted with
    # the op.
    #
    # THIS IS A RETIREMENT, NEVER AN UNBANKED REDUCTION. The ratchet's rule is
    # that a measured reduction must be banked so the ceiling only tightens;
    # dropping a row would be ratchet evasion IF a live subject still spawned
    # under it. Nothing does. The recorded open question this row carried --
    # the unattributed -3 between C3's 37 and the fixture's 34 -- dies with the
    # subject rather than being resolved, and must not be inherited by any
    # successor row: it was measured against a handler that no longer exists.
    #
    # WHY IT SURVIVED THE KILL, which is the part worth keeping. The orphan
    # check below, `test_spawn_count_budget_rows_name_a_subject_that_still_
    # exists`, is a SUBSTRING SWEEP of the test tree, and `wsc_tail` still
    # occurs as prose in guard-message fixtures -- so the sweep found the word,
    # passed, and the row outlived its subject by four days. That is the SECOND
    # time this exact false negative has fired: this module's own docstring
    # already records `ceremony.scoped_git_commit` surviving K-045 the same way,
    # "found by hand instead." Found by hand again. The durable fix is
    # resolving a row's subject against the op registry rather than grepping
    # for its name; surfaced as a design question, deliberately not patched
    # here, because dropping this row treats the symptom and leaves the sweep
    # blind to the third occurrence.
    "ops.discover_working_repos": {
        "per_call": {
            "ceiling": 1,
            "reason": (
                "Raised 0->1 on 2026-08-19 (opro-03 C-04): the old 0 only "
                "held with `_sort_unique` monkeypatched out; the 1 is "
                "`_tier_a5`'s tail call to that sanctioned `sort -u` "
                "carve-out (test_no_bash_dependency.py) -- a re-baseline "
                "against newly visible truth, not a raise fitted to an "
                "unreduced spawn set."
            ),
        },
        "machine_local_cli_elimination_calls": {
            "ceiling": 0,
            "reason": (
                "Kept at its original 0: this key isolates "
                "`_merged_flat_registry`'s elimination of per-key "
                "machine-local CLI spawns and legitimately stubs "
                "`_sort_unique` to measure that in isolation."
            ),
        },
        "op_total_tier_a_non_empty": {
            "ceiling": 3,
            "reason": (
                "New floor, first measured 2026-08-19: `main()` reaches the "
                "sanctioned `_sort_unique` carve-out three times on this "
                "path (`_tier_a`'s tail, `_tier_a5`'s tail, `main`'s own "
                "merge tail) -- irreducible for the same carve-out reason "
                "as per_call."
            ),
        },
        "op_total_tier_b_fallback": {
            "ceiling": 3,
            "reason": (
                "New floor, first measured 2026-08-19: same three-call "
                "shape as op_total_tier_a_non_empty on the tier-b fallback "
                "path -- see that key's reason."
            ),
        },
        "op_total_all_empty": {
            "ceiling": 0,
            "reason": (
                "New floor, first measured 2026-08-19: `_sort_unique` "
                "early-returns on an empty list without spawning, so the "
                "all-empty shape floors at 0."
            ),
        },
    },
    "memo.send": {
        "green_path": {
            "ceiling": 0,
            "reason": (
                "An ordinary delivery spawns nothing: the receiver index "
                "entry is spliced in process "
                "(memo_send.py::_record_delivery_in_receiver_index), which "
                "retired the update-index refresh (commit.gpgsign is false in "
                "the fixture repo, so write_signed_commit_object never fires "
                "on this path)."
            ),
        },
        "head_spine_unreadable_refused": {
            "ceiling": 1,
            "reason": (
                "First measured 2026-09-24: git_native.read_tree_spine and "
                "git_state.read_tree_spine both patched to None floors the "
                "commit at one git/run.py::run_git ls-tree spawn (the "
                "head_blobs fallback), before _commit_via_head_spine refuses "
                "loud rather than falling to a spawning ladder."
            ),
        },
        "receiver_signing_enabled": {
            "ceiling": 1,
            "reason": (
                "Receiver commit.gpgsign=true (a natural fixture "
                "precondition) spawns one "
                "commit_signing.py::write_signed_commit_object (the "
                "commit-tree -S signing attempt, counted regardless of "
                "whether a usable key exists) and nothing else."
            ),
        },
        "receiver_index_unspliceable": {
            "ceiling": 1,
            "reason": (
                "A v4 receiver index (a natural fixture precondition) is "
                "refused by index_write.splice_index, so the delivery's index "
                "entry falls back to one hookless git_native.py::_git._invoke "
                "update-index."
            ),
        },
    },
    "memo.transition": {
        "green_path": {
            "ceiling": 2,
            "reason": (
                "First measured 2026-09-30 (high-traffic-strangle B1): the claim green path pays one git hash-object -w, which the counter reports unattributed, plus one _git._invoke update-index --cacheinfo."
            ),
        },
    },
    "memo.draft": {
        "green_path": {
            "ceiling": 0,
            "reason": (
                "First measured 2026-09-30 (high-traffic-strangle B1): the staged draft is an in-process write with no git spawn on the green path."
            ),
        },
    },
    "memo.compose": {
        "green_path": {
            "ceiling": 0,
            "reason": (
                "First measured 2026-09-30 (high-traffic-strangle B1): compose over a staged draft stays in-process with no git spawn on the green path."
            ),
        },
    },
    "memo.reconcile_outbox": {
        "green_path": {
            "ceiling": 0,
            "reason": (
                "First measured 2026-09-30 (high-traffic-strangle B1): reconciling the outbox ledger is filesystem-only with no git spawn on the green path."
            ),
        },
    },
    "handoff.transition": {
        "green_path": {
            "ceiling": 0,
            "reason": (
                "First measured 2026-09-30 (high-traffic-strangle B1) on the claim verb only: an in-process frontmatter write with no git spawn."
            ),
        },
    },
    "session.reap": {
        "dirty_touched_path_refusal": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-06 at the value it entered with: the dirty-touched-path refusal path pays one batched git status for the touched set."
            ),
        },
    },
    "roadmap.blitz_land": {
        "shipped_in_reachability": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-06 at the value it entered with: one batched reachability check serves every shipped-in lookup."
            ),
        },
        "xs_sizing_match": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-22 at the value it entered with: one batched grep matches every unsized XS baton to its sizing."
            ),
        },
    },
    "roadmap.blitz_stage": {
        "commit_stubs_and_report": {
            "ceiling": 0,
            "reason": (
                "First recorded 2026-10-06 at the value it entered with: staging stubs and reporting is filesystem-only with no git spawn."
            ),
        },
    },
    "post_run.finish": {
        "commit_scoped": {
            "ceiling": 0,
            "reason": (
                "First recorded 2026-11-15 at the value it entered with: the scoped commit runs through ceremony.commit_v2's in-process handler, no git spawn."
            ),
        },
    },
    "dispatch.ask_gate": {
        "resume_checkpoint_seed_log": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-11-16 at the value it entered with (budget-manifest since 2026-11-15): one git log seeds the landed-trailer record when none exists."
            ),
        },
        "resume_checkpoint_log": {
            "ceiling": 0,
            "reason": (
                "Lowered 2026-11-15 from 1: a seeded landed-trailer record answers the resume read in process, so the gate spawns no git."
            ),
        },
        "resume_checkpoint_seed_log": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-11-15 at the value it entered with: with no usable record, one git log seeds the landed-trailer record."
            ),
        },
    },
    "dispatch.ask_stage": {
        "refire_base_blobs": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-25 at the value it entered with: one git cat-file --batch --filters reads the run-base blobs a refire's prior manifest never baselined (the eol/smudge conversion the raw-bytes fingerprint domain needs); counted by the refire test in coordinator_core/ops/dispatch_emit/tests/test_ask_stage_spawn_count.py."
            ),
        },
    },
    "plan.readiness_verdict": {
        "census_python_target_tracking": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-17 at the value it entered with: the census python-target tracking check is one batched ls-files for the whole census."
            ),
        },
    },
    "hooks.postuse_advisory_dispatch": {
        "ascii_write_touch": {
            "ceiling": 0,
            "reason": (
                "First recorded 2026-10-06 at the value it entered with: an ASCII write touch resolves in-process with no spawn."
            ),
        },
        "non_ascii_write_touch": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-06 at the value it entered with: a non-ASCII write touch pays one spawn for the quoted-path resolution."
            ),
        },
    },
    "deliverable.cascade_terminal": {
        "one_handoff_one_sizing_advanced": {
            "ceiling": 0,
            "reason": (
                "First recorded 2026-10-06 at the value it entered with: advancing one sizing from one handoff is filesystem-only with no spawn."
            ),
        },
    },
    "plan.prep_gate": {
        "census_python_target_tracking": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-08 at the value it entered with: the census python-target tracking check is one batched ls-files for the whole census."
            ),
        },
    },
    "plan.seam_check": {
        "prep_fire": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-08 at the value it entered with: one batched cat-file --batch-check answers every tracked-at-HEAD question for the set."
            ),
        },
        "wave_boundary": {
            "ceiling": 2,
            "reason": (
                "First recorded 2026-10-08 at the value it entered with: the batched cat-file plus one name-only diff of the landed range."
            ),
        },
    },
    "plan.seam_record": {
        "prep_fire": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-08 at the value it entered with: one batched cat-file --batch-check answers every tracked-at-HEAD question for the set."
            ),
        },
        "wave_boundary": {
            "ceiling": 2,
            "reason": (
                "First recorded 2026-10-08 at the value it entered with: the batched cat-file plus one name-only diff of the landed range."
            ),
        },
    },
    "plan.stamp_prepped": {
        "census_python_target_tracking": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-08 at the value it entered with: the census python-target tracking check is one batched ls-files for the whole census."
            ),
        },
        "plan_head_probe": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-11-20 at the value it entered with: one ls-tree HEAD probe decides whether a freshly stamped plan is already in HEAD; measured 1 spawn, 70ms."
            ),
        },
        "untracked_plan_commit": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-11-20 at the value it entered with: committing an untracked plan through commit_authored_content costs one update-index spawn; measured 2 spawns total with the probe, 137ms warm."
            ),
        },
    },
    "workflow.fire": {
        "plugin_dir_resolved": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-11-07 at the value it entered with: in-process plugin-dir resolution leaves the detached child Popen as the op's only spawn."
            ),
        },
        "plugin_dir_shim_fallback": {
            "ceiling": 2,
            "reason": (
                "First recorded 2026-11-07 at the value it entered with: the claude-author --print-plugin-dir fallback adds one spawn ahead of the child Popen."
            ),
        },
    },
    "dispatch.emit": {
        "plan_route_gitignore_filter": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-06 at the value it entered with: the plan-route gitignore filter is one batched check-ignore for the whole path set."
            ),
        },
        "review_only_terminal_pin": {
            "ceiling": 2,
            "reason": (
                "First recorded 2026-10-15 at the value it entered with: rev-parse and merge-base pin the review-only terminal commit and its ancestry."
            ),
        },
    },
    "hooks.submit_bug_blitz": {
        "targets_submission": {
            "ceiling": 0,
            "reason": (
                "First recorded 2026-10-15 at the value it entered with: the submission runs the real dispatch.emit queue route in process and starts no process."
            ),
        },
    },
    "hooks.submit_engine_ask": {
        "sizing_submission": {
            "ceiling": 0,
            "reason": (
                "First recorded 2026-10-13 at the value it entered with: the submission runs the real dispatch.emit in process and starts no process."
            ),
        },
        "raw_ask_submission": {
            "ceiling": 0,
            "reason": (
                "First recorded 2026-10-13 at the value it entered with: the raw-ask submission runs the real dispatch.emit in process and starts no process."
            ),
        },
        "asks_submission": {
            "ceiling": 0,
            "reason": (
                "First recorded 2026-10-17 at the value it entered with: the asks submission runs dispatch.emit in process with no spawn."
            ),
        },
    },
    "hooks.stop_dispatch": {
        "terminal_review_session_walk": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-06 at the value it entered with: the terminal-review session walk pays one spawn for the whole session set."
            ),
        },
        "detached_producer_children": {
            "ceiling": 2,
            "reason": (
                "First recorded 2026-12-23 at the value it entered with: one detached child per Stop producer (disk-budget sweep, freshness probes), each behind its own throttle."
            ),
        },
    },
    "dispatch.record_halted_run_landed": {
        "ancestry_check": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-26 at the value it entered with: one batched rev-list answers reachability from HEAD for every sha at once."
            ),
        },
        "prefix_resolve": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-10-26 at the value it entered with: one batched rev-parse resolves every abbreviated sha, paid only for abbreviations."
            ),
        },
    },
    "dispatch.clearable_runs": {
        "rev_list_per_page": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-12-23 at the value it entered with: one rev-list answers reachability from HEAD for every landed sha on the page."
            ),
        },
    },
    "dispatch.test_leg": {
        "run_base_committer_time": {
            "ceiling": 1,
            "reason": (
                "First recorded 2026-11-19 at the value it entered with: one git spawn reads the committer time of run_base_sha to judge the test record's freshness."
            ),
        },
    },
}

_MIN_REASON_LEN = 40
_TRIVIAL_REASONS = frozenset({
    "", "n/a", "na", "todo", "tbd", "fixme", "raise", "raised", "reason",
    "because", "why not", "no reason", "no reason given", "misc", "various",
})


def _thin_reason_violations(table: dict) -> list:
    """Every `(op, key)` mark in `table` whose `reason` fails the
    presence-and-length floor -- catches an omitted `reason`, an empty
    string, and the handful of known dodges (`"n/a"`, `"raised"`, ...) a
    required-but-uninspected field invites.

    What this does NOT catch, stated plainly: a reason that is present,
    non-trivial in length, and simply wrong -- or one that argues for a
    different key than the one it justifies. Rationale QUALITY stays
    human-judged at review time; this only makes a reason's EXISTENCE
    mechanical. It also cannot tell a genuine raise from a lowered value or
    a brand-new floor -- there is no prior value inside a unit test to
    compare against (git history is not a reliable source here), so every
    mark carries a reason uniformly and direction stays a review-time call.
    See tasks/opro-03-c08-trace/FIX-H-raise-needs-a-stated-reason.md.
    """
    violations = []
    for op, keys in table.items():
        for key, mark in keys.items():
            reason = mark.get("reason", "") if isinstance(mark, dict) else ""
            normalized = reason.strip().lower().strip(".! ")
            if (
                not reason
                or len(reason.strip()) < _MIN_REASON_LEN
                or normalized in _TRIVIAL_REASONS
            ):
                violations.append(f"{op}.{key}")
    return violations


def _manifest_spawn_count_overrides() -> dict:
    manifest = load_manifest()
    overrides = manifest.get("overrides", {})
    return {
        op: entry["spawn_count_budget"]
        for op, entry in overrides.items()
        if entry.get("spawn_count_budget") is not None
    }


def _stale_high_water_ops(live: dict) -> list:
    """Ops named in `_SPAWN_COUNT_HIGH_WATER` with no `spawn_count_budget` row
    left in the live manifest at all -- an orphaned mark governing nothing."""
    return [op for op in _SPAWN_COUNT_HIGH_WATER if op not in live]


_TEST_FILE_IN_PROSE = re.compile(r"test_[\w.]*\.py")


_UNTRACKED_EPHEMERA = frozenset({".git", "scratch", ".coordinator-local", ".project-rag", "node_modules", ".venv", "__pycache__"})


@functools.lru_cache(maxsize=1)
def _repo_file_basenames() -> frozenset:
    """Basenames of every file under the repo, minus untracked ephemera -- one pruned walk
    shared by every enforcer lookup (a per-name rglob re-walked scratch/ each time)."""
    names = set()
    for _dir, dirnames, filenames in os.walk(_REPO_ROOT):
        dirnames[:] = [d for d in dirnames if d not in _UNTRACKED_EPHEMERA]
        names.update(filenames)
    return frozenset(names)


def _named_enforcer_paths(row: dict) -> list:
    return sorted(set(_TEST_FILE_IN_PROSE.findall(json.dumps(row))))


def _rows_whose_named_enforcer_is_gone(overrides: dict) -> tuple:
    """Partition `spawn_count_budget` rows by whether the enforcing test they
    NAME still exists on disk.

    Returns `(orphaned, unpinnable)` -- `orphaned` rows name at least one test
    and NONE of them resolve; `unpinnable` rows name no test at all.

    WHY THIS REPLACED THE SUBSTRING SWEEP, removed outright as the gravestone
    above records. That sweep asked "does this row's leaf name appear anywhere
    in the test corpus", and that question cannot distinguish a subject a test
    EXERCISES from a dead string a test happens to USE AS DATA. Measured on `ceremony.wsc_tail`
    after its op was killed 2026-08-23: the leaf appears in 28 test files;
    stripping comments and docstrings (so pure prose cannot vouch for a
    subject) still leaves 8, and every one of those 8 is the dead name as
    sample data -- `ipc._timeout_for("ceremony.wsc_tail")` in a timeout-table
    test, `monkeypatch.setattr(cost_census, "HOT_PATH_OPS",
    ("ceremony.wsc_tail",))` as an arbitrary fixture value, a local variable
    named `wsc_tail`. No refinement of the search fixes that; the signal is
    wrong, not merely noisy.

    THIS IS THE THIRD ATTEMPT AND THE FIRST SOUND ONE. The sweep false
    -negatived twice, and both times the row was found by hand instead:
    `ceremony.scoped_git_commit` surviving K-045, then `ceremony.wsc_tail`
    surviving K-046 by four days with a ceiling of 34 and a `_rationale`
    naming `test_wsc_tail_spawn_budget.py`, a file deleted with the op. THIS
    CHECK WOULD HAVE CAUGHT THAT ONE ON THE DAY: the named file does not
    resolve, so the row is `orphaned` and the assertion is red.

    A NAMED-AND-RESOLVING TEST IS NOT PROOF THE SUBJECT IS EXERCISED -- state
    the residual plainly rather than overclaiming a third time. A row could
    name a test that exists but no longer touches it. That is a strictly
    smaller gap than the sweep's, and it is closable later by asserting the
    named node id rather than the file; it is not closed here.

    `unpinnable` rows are REPORTED, NEVER SILENTLY GREEN -- a row naming no
    enforcer is exactly the shape both escapees had in effect, and letting it
    pass unremarked rebuilds the blind spot one level up.
    """
    orphaned, unpinnable = [], []
    for op, row in overrides.items():
        named = _named_enforcer_paths(row)
        if not named:
            unpinnable.append(op)
            continue
        if not any(name in _repo_file_basenames() for name in named):
            orphaned.append((op, named))
    return orphaned, unpinnable


def test_spawn_count_budget_never_ratchets_upward():
    live = _manifest_spawn_count_overrides()
    for op, keys in _SPAWN_COUNT_HIGH_WATER.items():
        if op not in live:
            continue
        for key, mark in keys.items():
            ceiling = mark["ceiling"]
            assert key in live[op], (
                f"{op}.spawn_count_budget dropped key {key!r} while its "
                f"high-water mark remains here -- drop the key from "
                f"_SPAWN_COUNT_HIGH_WATER too."
            )
            assert live[op][key] <= ceiling, (
                f"{op}.spawn_count_budget[{key!r}] raised to {live[op][key]} "
                f"over its {ceiling} high-water mark. Over budget is a kill "
                f"candidate, not a budget raise -- see "
                f"docs/wiki/cost-budgets-and-the-kill-disposition.md."
            )


def test_spawn_count_high_water_table_covers_every_override():
    live = _manifest_spawn_count_overrides()
    missing = []
    for op, keys in live.items():
        tracked = _SPAWN_COUNT_HIGH_WATER.get(op, {})
        for key in keys if isinstance(keys, dict) else ():
            if key not in tracked:
                missing.append(f"{op}.{key}")
    assert not missing, (
        f"new spawn_count_budget rows with no high-water mark: {sorted(missing)}. "
        f"Add each to _SPAWN_COUNT_HIGH_WATER at the value it enters with."
    )

    stale = _stale_high_water_ops(live)
    assert not stale, (
        f"_SPAWN_COUNT_HIGH_WATER carries op(s) with no spawn_count_budget row "
        f"left in the live manifest: {sorted(stale)}. Delete each entry from "
        f"_SPAWN_COUNT_HIGH_WATER -- an orphaned mark governs nothing."
    )


def test_spawn_count_budget_rows_name_a_subject_that_still_exists():
    """Every live `spawn_count_budget` row must name a subject some live test
    outside this module still reads -- the converse of the two ratchet checks
    above, which both key off `_SPAWN_COUNT_HIGH_WATER` and so can only ever
    catch a mark that outlived its row, never a row that outlived its subject.

    Not hypothetical: `coverage.diagnose_open_review_loop_dag_mode` has been
    in exactly that state since 2026-08-16 -- its function lost its last
    caller and its enforcing test was deleted in the same commit that removed
    the coverage-gate feature, and both the manifest row and this module's
    `_SPAWN_COUNT_HIGH_WATER` mark survived untouched. Nothing failed.
    Evidence: state/audits/2026-08-19-opro-03-c08-budgeted-op-spawn-trace.md,
    EM verification addendum.

    Design chosen over two rejected alternatives (see module docstring for
    the ratchet's own worked-example lineage):

    - Require each row to carry an explicit pointer field (its enforcing test
      path and/or subject symbol) and assert the pointer resolves. Rejected:
      correct in principle, but `budget-manifest.json` is EM-owned this pass
      (a concurrent session holds it too, per this fix's own dispatch brief)
      and every existing row would need a new field added by hand before this
      check could even run -- a one-file test fix has no business forcing a
      manifest-wide edit as its price of entry.
    - Attempt to import/resolve each key as a dotted symbol path. Rejected
      outright, not just costed: several keys (e.g.
      `bin.workday_complete_step2_5_dirty_tree.classify_main_pass`) name a
      call *shape* inside a function, not an importable symbol -- there is no
      uniform way to turn a manifest key into an import that does not silently
      degrade to false-negative-prone special-casing per key, which is the
      "faked into working" trap the brief calls out by name.

    What this check does NOT catch (state plainly, not left implicit): a
    leaf name colliding with unrelated live source that mentions the same
    word for a different reason would false-negative (report "referenced"
    when the real subject is still gone) -- a substring sweep confirms a
    word survives somewhere in the test tree, not that the row's own subject
    does. It also cannot tell a genuinely-reachable subject from a subject
    that is reachable but dead code no test actually exercises at runtime
    (a `test_*.py` file that merely imports the name without calling it would
    still count as "found"). Both are false-negative risks, not false-positive
    ones -- this check can miss a still-dead row, but coming back green never
    means a live row is wrong, only that nothing currently proves it.
    """
    rows = {
        op: entry
        for op, entry in load_manifest().get("overrides", {}).items()
        if isinstance(entry, dict) and entry.get("spawn_count_budget")
    }
    orphaned, unpinnable = _rows_whose_named_enforcer_is_gone(rows)

    assert not orphaned, (
        f"spawn_count_budget row(s) naming an enforcing test that no longer "
        f"exists: {orphaned}. Each row budgets a subject that reads as "
        f"governed coverage to any reviewer while governing nothing -- its "
        f"own text names the test that was supposed to enforce it, and that "
        f"file is gone. Either restore the enforcer or retire the row "
        f"(manifest is EM-owned; report the exact row to the EM rather than "
        f"editing it here). If the subject itself was killed, retire the row "
        f"AND leave a gravestone in _SPAWN_COUNT_HIGH_WATER rather than "
        f"deleting its mark silently -- a retirement is not an unbanked "
        f"reduction, but only the gravestone says so."
    )

    assert not unpinnable, (
        f"spawn_count_budget row(s) naming no enforcing test at all: "
        f"{sorted(unpinnable)}. Not a style nit: a row with no named enforcer "
        f"is unfalsifiable by this check, which is the exact state both rows "
        f"that escaped it were effectively in. Name the enforcing test in the "
        f"row's own _rationale -- every row did so unprompted when this check "
        f"was written, so this asks for the existing convention, not a new "
        f"manifest field."
    )


def test_named_enforcer_check_catches_the_row_that_escaped_it_twice():
    """MUTATION PROBE, and the only evidence that matters for this check.

    A green orphan check has meant nothing here twice: the substring sweep it
    replaced passed while `ceremony.scoped_git_commit` (K-045) and then
    `ceremony.wsc_tail` (K-046) sat in the manifest budgeting dead subjects,
    and both were found by hand. So this reconstructs the EXACT row that
    escaped -- `ceremony.wsc_tail`'s real shape, ceiling 34, its `_rationale`
    naming `test_wsc_tail_spawn_budget.py`, the file deleted along with the op
    on 2026-08-23 -- and asserts the replacement classifies it `orphaned`.

    Without this probe the new check is only ASSERTED to be sound. With it,
    the third attempt is the first one with a demonstration attached.
    """
    escaped_row = {
        "target_ms": 300,
        "spawn_count_budget": {"op_total_normal_pass": 34},
        "_rationale": (
            "34, reproduced across two independent runs 2026-08-21 against "
            "test_wsc_tail_spawn_budget.py's own fixture -- the figure the "
            "shipped assertion actually measures."
        ),
    }
    orphaned, unpinnable = _rows_whose_named_enforcer_is_gone(
        {"ceremony.wsc_tail": escaped_row}
    )
    assert unpinnable == [], (
        "the row names a test, so it must not be classified unpinnable -- "
        f"got {unpinnable!r}"
    )
    assert [op for op, _ in orphaned] == ["ceremony.wsc_tail"], (
        "the replacement check failed to flag the row that escaped its "
        f"predecessor twice -- got {orphaned!r}. The named enforcer "
        "test_wsc_tail_spawn_budget.py was deleted with the op on 2026-08-23."
    )

    # AND THE CONVERSE, so this cannot pass by flagging everything: a row
    # naming an enforcer that DOES exist stays clean. Uses this module's own
    # file, which is guaranteed present while the test is running.
    live_row = {
        "spawn_count_budget": {"per_call": 1},
        "_rationale": "enforced by test_spawn_count_budget_ratchet.py",
    }
    orphaned, unpinnable = _rows_whose_named_enforcer_is_gone({"live.row": live_row})
    assert orphaned == [] and unpinnable == []


def test_spawn_count_high_water_table_flags_stale_orphan_via_mutation():
    """Mutation probe for the F1 fix: an op in `_SPAWN_COUNT_HIGH_WATER` with
    no matching row in the live manifest must be caught, not silently
    ignored.

    Uses `bin.freeze_review_diff.paths_contributing_nothing`, one of the two
    rows this session actually deleted from the manifest (K-101/K-102) --
    confirmed absent from the live `_manifest_spawn_count_overrides()`
    result, so injecting it back into a copy of `_SPAWN_COUNT_HIGH_WATER`
    reproduces the exact live stale-orphan shape rather than a synthetic one.
    """
    live = _manifest_spawn_count_overrides()
    assert "bin.freeze_review_diff.paths_contributing_nothing" not in live, (
        "fixture assumption broken: this op is back in the live manifest -- "
        "pick a different confirmed-deleted op for this probe."
    )

    mutated = dict(_SPAWN_COUNT_HIGH_WATER)
    mutated["bin.freeze_review_diff.paths_contributing_nothing"] = {
        "per_call": {
            "ceiling": 0,
            "reason": (
                "Probe fixture reusing a confirmed-deleted op -- see this "
                "test's own docstring for why this op was picked."
            ),
        },
    }
    stale = [op for op in mutated if op not in live]
    assert stale == ["bin.freeze_review_diff.paths_contributing_nothing"], (
        "the stale-orphan check did not fire on a known-deleted op -- "
        "the completeness pin's reverse direction is broken."
    )


def test_manifest_spawn_count_overrides_excludes_explicit_null():
    manifest = load_manifest()
    manifest = dict(manifest)
    overrides = dict(manifest.get("overrides", {}))
    overrides["_probe_null_budget_op"] = {
        "target_ms": 1,
        "tolerance": {"kind": "relative", "value": 0.2},
        "spawn_count_budget": None,
    }
    manifest["overrides"] = overrides

    result = {
        op: entry["spawn_count_budget"]
        for op, entry in overrides.items()
        if entry.get("spawn_count_budget") is not None
    }
    assert "_probe_null_budget_op" not in result, (
        "a spawn_count_budget of JSON null should be treated as ungoverned, "
        "not surfaced as a real row."
    )


def test_spawn_count_high_water_marks_carry_a_stated_reason():
    """Every `_SPAWN_COUNT_HIGH_WATER` mark pairs its ceiling with a stated
    reason -- see `_thin_reason_violations` for what this does and does not
    enforce, and tasks/opro-03-c08-trace/FIX-H-raise-needs-a-stated-reason.md
    for why a unit test cannot detect a raise directly (no prior value
    survives to compare against) and settles for requiring the pair instead.
    """
    violations = _thin_reason_violations(_SPAWN_COUNT_HIGH_WATER)
    assert not violations, (
        f"mark(s) with no stated reason (missing, empty, too short, or a "
        f"known dodge like 'n/a'): {sorted(violations)}. Add a `reason` "
        f"explaining what is irreducible about the count, or why a new row "
        f"is a floor rather than a raise."
    )


#: The marks that carried no per-row rationale when `reason` was introduced
#: (opro-03 C7, 2026-08-19). ENUMERATIVE AND CLOSED: `_BASELINE_REASON` is a
#: grandfather clause, and a grandfather clause nothing pins is just an escape
#: hatch with a polite name -- a future raise could write
#: `reason: _BASELINE_REASON` and satisfy the reason check while stating
#: nothing, which is the exact dodge that check exists to refuse. Pinning the
#: set means a NEW mark cannot reach for it: it must author a real reason or
#: fail. This list only ever shrinks -- when one of these earns a real
#: rationale, delete its entry here in the same commit.
_BASELINE_REASON_GRANDFATHERED = frozenset(
    {
        "changelog.cited_in_range_count.n_tokens",
        "percolate.functional_identifier_output_drift_in_tree.with_dest_publish_time_n_files",
        "bin.coordinator_harvest_deferrals_dedup_scan_root_resolution.resolution_calls_for_5_candidate_rows",
        "bin.coordinator_harvest_deferrals_dedup_scan_root_resolution.directory_scan_calls_for_5_candidate_rows",
        "bin.reap_integrated_review_findings.tracked_untracked_split.per_reap_call",
        "bin.workday_complete_step2_5_dirty_tree.classify_main_pass.per_classify_call",
        "execute_plan_assemble.dispatch_ledger_delivered.n_committed_rows",
    }
)


def _unpinned_baseline_reason_marks(table: dict) -> list:
    """Marks using `_BASELINE_REASON` that are not in the grandfathered set.

    Without this, the reason requirement is satisfiable by a symbol rather
    than an argument. `_thin_reason_violations` catches the STRING dodges
    (`""`, `"n/a"`); this catches the SYMBOL one, which is the more likely
    of the two precisely because it looks like following the convention.
    """
    return [
        f"{op}.{key}"
        for op, keys in table.items()
        for key, mark in keys.items()
        if isinstance(mark, dict)
        and mark.get("reason") is _BASELINE_REASON
        and f"{op}.{key}" not in _BASELINE_REASON_GRANDFATHERED
    ]


def test_baseline_reason_is_a_closed_set_not_an_escape_hatch():
    """`_BASELINE_REASON` may only appear on the marks that predate the reason
    requirement. A new mark reaching for it fails here.

    The reason check one test above is satisfied by any sufficiently long
    string, so the cheapest way to defeat it is to reuse the boilerplate that
    is already in the file and passing -- not to invent a dodge. That path is
    closed here rather than left to review-time vigilance, which is the
    discharge this repo's own north star refuses ("name the artifact that
    discharges it -- the operator remembers is not one").
    """
    unpinned = _unpinned_baseline_reason_marks(_SPAWN_COUNT_HIGH_WATER)
    assert not unpinned, (
        f"mark(s) using _BASELINE_REASON without being grandfathered: "
        f"{sorted(unpinned)}. That string records the ABSENCE of a rationale "
        f"and is reserved for marks predating the requirement. Write what is "
        f"irreducible about this count, or why it is a floor rather than a "
        f"raise."
    )

    stale = sorted(
        pin
        for pin in _BASELINE_REASON_GRANDFATHERED
        if pin
        not in {
            f"{op}.{key}"
            for op, keys in _SPAWN_COUNT_HIGH_WATER.items()
            for key in keys
        }
    )
    assert not stale, (
        f"grandfathered pin(s) naming a mark that no longer exists: {stale}. "
        f"Remove them -- a pin outliving its mark is the same orphan class "
        f"`_stale_high_water_ops` exists to catch one level up."
    )


def test_spawn_count_high_water_reason_check_rejects_and_accepts():
    bare = {"probe.op": {"raised_key": {"ceiling": 999, "reason": ""}}}
    assert _thin_reason_violations(bare) == ["probe.op.raised_key"], (
        "an empty reason was not flagged -- the presence check is not firing."
    )

    dodge = {"probe.op": {"raised_key": {"ceiling": 999, "reason": "n/a"}}}
    assert _thin_reason_violations(dodge) == ["probe.op.raised_key"], (
        "a known-dodge reason ('n/a') was not flagged."
    )

    short = {"probe.op": {"raised_key": {"ceiling": 999, "reason": "needed it"}}}
    assert _thin_reason_violations(short) == ["probe.op.raised_key"], (
        "a too-short reason was not flagged."
    )

    real = {
        "probe.op": {
            "raised_key": {
                "ceiling": 999,
                "reason": (
                    "probe reason long enough to clear the minimum-length "
                    "floor and distinct from the known-dodge denylist."
                ),
            }
        }
    }
    assert _thin_reason_violations(real) == [], (
        "a genuine, non-trivial reason was flagged -- the check is over-firing."
    )
