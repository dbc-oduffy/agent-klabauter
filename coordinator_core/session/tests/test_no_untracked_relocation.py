"""Repo-wide guard: no raw file relocation strands a touch-claim.

The defect this guards: a touch-claim names a path, and a path is not a
file. When something moves a claimed file with a bare ``shutil.move`` /
``os.rename`` / ``os.replace`` / ``Path.rename`` / ``Path.replace``, the
claim keeps pointing at a path that no longer exists, and the file's new
location -- the one actually holding the session's work -- reads as
"untouched by this session" and drops out of the safe-commit offer. See
``docs/plans/2026-08-06-relocation-re-declares-the-touch-claim.md`` for the
full mechanism, and ``coordinator_core.session.scope.relocate_touched_path``
(that plan's C1) for the fix: it performs the move AND, when the source is
currently T-claimed by this session, re-declares the claim on the
destination before moving.

**This is a STATIC AST scan, not a runtime checker.** Whether a given
source path was ACTUALLY claimed by a live session at the moment of a given
call is a fact about that session's ``touched.txt``, not something a
static scan of source code can ever observe. That claimed-source property
is what the plan's C3 chunk's discriminator decided, site by site, when it
built the allow-list below (`## Site classification` in the plan body,
committed at ``15a61ab69``) -- this test does not re-derive that judgment,
it only enforces the mechanical half: "route through
``relocate_touched_path`` (directly or via a documented fail-open fallback
that calls it first), or be a reasoned, enumerated exception." A green run
of this guard is not proof no claim ever strands at runtime; it is proof
that every relocation call site in scope is one C3 examined and either
migrated onto the helper or explained.

Negative-spec -- scope of this guard, read before extending it:
    - A temp-file-then-rename publish is recognized structurally by
      ``_is_tmp_publish`` and never reaches the allow-list: an
      ``os.rename``/``os.replace``/``Path.rename``/``Path.replace`` whose
      source is a temp-named local the enclosing function bound itself. The
      allow-list holds only the genuine exceptions, each with a hand-written
      reason.
    - Static AST scan only. It does not import or execute any scanned
      module. Do NOT widen it into a runtime/execution check.
    - Test files ARE included in the scan (unlike the sibling guard
      ``test_no_bare_argv0_script_launch.py``, which excludes them). A raw
      relocation performed by a test's own setup fixture is still a raw
      relocation, and the plan's C3 classification pass deliberately
      classified several of them (pytest ``tmp_path`` fixtures resolve
      outside any real worktree, so nothing is claimable there) plus one
      load-bearing exception: ``test_claims.py``'s own characterization
      test, which uses a raw ``shutil.move`` ON PURPOSE to document the
      pre-fix stranded shape this whole plan exists to close. That test
      must keep working, so its call site is allow-listed by name, not
      excluded by directory.
    - ``.rename(...)`` / ``.replace(...)`` (no module prefix) are matched
      ONLY when called with exactly one positional argument and no
      keywords -- ``Path.rename(target)`` / ``Path.replace(target)``'s
      exact shape. ``str.replace(old, new)`` always takes >= 2 positional
      arguments and so never matches; this keeps the scan from drowning in
      unrelated string-replace call sites while still catching every
      ``Path``-shaped rename/replace an eyeball can find in this tree.
      This is a heuristic, not a type check -- an exotic single-argument
      ``.rename()``/``.replace()`` on some other class would false-positive
      and need its own allow-list entry with a reason, same as any other
      finding.
    - Scope is ``coordinator_core/`` and ``coordinator/bin/`` (matching the
      plan's own C3 sweep root) -- files under either tree, any extension
      (``coordinator/bin`` has extensionless scripts).
    - Import-alias resolution (``import shutil as sh``, ``from os import
      rename``, ``m = shutil; m.move(...)``) is handled by tracing each
      module's own ``Import``/``ImportFrom`` nodes plus one level of local
      reassignment (the same ``_find_assignment``/enclosing-scope approach
      ``test_no_bare_argv0_script_launch`` uses) -- see ``_build_alias_map``/
      ``_resolve_module_base`` below. What is still OUT OF SCOPE, disclosed
      rather than silently missed: a module object reached through anything
      other than a simple local ``name = expr`` chain -- attribute access via
      ``getattr(shutil, "move")``, wildcard imports (``from os import *``),
      a module object passed in as a function *parameter* rather than
      assigned in the same scope, or a tuple/multi-target assignment
      (``mod_a, mod_b = os, shutil``) -- none of these are traced, and a call
      routed through one of them escapes this scan the same way the
      pre-fix aliasing blind spot did.

Spec backlink: ``pln-a-relocated-file-re-declares-i-b9d010``
(C6), its `## Site classification` section (the provenance for every
allow-list entry below), and
``coordinator_core.test_no_bare_argv0_script_launch`` (the house pattern
this guard's shape and drift test are copied from).
"""

from __future__ import annotations

import ast
import functools
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

pytestmark = pytest.mark.complete

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCAN_ROOTS = (_REPO_ROOT / "coordinator_core", _REPO_ROOT / "coordinator" / "bin")

# {(root-name, relative-path-from-that-root, enclosing-function-name,
#   callee-kind, call-signature, ordinal): reason}
#
# Keyed on the enclosing function rather than a line number -- see
# `_find_enclosing_function_name`/`_key_for_call` below for the exact
# resolution rule, including the `_MODULE_LEVEL` sentinel. The call's own
# identity -- `call-signature`, an `ast.unparse` of the call node itself --
# is what disambiguates two-or-more same-kind calls in one function, NOT a
# positional ordinal: a positional ordinal is re-keyed by inserting an
# unrelated same-kind call anywhere earlier in the group, which silently
# re-maps an already-approved entry onto the new call while reporting the
# untouched original site as "new" (see `test_ordinal_insertion_does_not_
# silently_reassign_an_approved_entry` below for the reproduction). Keying on
# the call's own text means inserting a neighbour changes NOTHING for any
# existing entry -- no key depends on what else is in its group. `ordinal`
# is now a narrow residual: it disambiguates two BYTE-IDENTICAL calls (same
# `call-signature`) inside one function, which is a real and legitimate
# collision (see the three `#2` entries below) -- those calls are
# interchangeable by construction, so sharing one reason across them is
# acceptable, and the same insertion hazard applies only within that
# narrower same-signature sub-group. A pure line shift above a guarded call
# site (an unrelated edit, a docstring line added earlier in the file, ...)
# does not change this key; a function rename, or a change to the call's own
# arguments, does, on purpose -- both are real semantic changes worth
# re-ratifying.
#
# Every entry's reason is the provenance for that entry -- either quoted
# from the plan's `## Site classification` table (the no-strand sites, and
# the two written directory-relocation residuals), or naming the plan chunk
# that added the call site (C1's own move; C4/C5's fail-open fallbacks; the
# C2/characterization test). An entry with no reason, or a bare path with no
# mapped value, fails `test_allowlist_entries_carry_a_reason` below -- the
# allow-list is data this test reads, not a place to silence a finding by
# appending a string.
_TMP_FIXTURE_REASON = (
    "test fixture: renames a file it created under pytest tmp_path, outside "
    "any session's claimable space"
)

_MACHINE_LOCAL_STATE_REASON = (
    "rotates or retires a machine-local log, spool, or route record under "
    "coordinator state outside the worktree, never a claimable work path"
)

_ALLOWED: Dict[Tuple[str, str, str, str, str, int], str] = {
    ('bin', '_unimatrix/adapters/agy.py', '_retire_child_route', 'os.replace', 'os.replace(next_pin, pin)', 1): _MACHINE_LOCAL_STATE_REASON,
    ('bin', '_unimatrix/adapters/agy.py', '_retire_child_route', 'os.replace', 'os.replace(record, custody)', 1): _MACHINE_LOCAL_STATE_REASON,
    ('bin', 'tests/test_unimatrix_codex_tui_idle_held_for_hook.py', 'go', 'os.replace', "os.replace(spool, spool.with_suffix('.hooked'))", 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_peer_router.py', 'go', 'Path.rename', "(spool / f'{mid}.json').rename(spool / f'{mid}.hooked')", 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_peer_router.py', 'go', 'Path.rename', "(spool / f'{mid}.json').rename(spool / f'{mid}.hooked')", 2): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_peer_router.py', 'go', 'Path.rename', "(spool / f'{mid}.claimed').rename(spool / f'{mid}.hooked')", 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_peer_router.py', 'go', 'Path.rename', "(spool / f'{mid}.json').rename(spool / f'{mid}.claimed')", 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_peer_router.py', 'go', 'Path.rename', "(spool / f'{mid}.json').rename(spool / f'{mid}.claimed')", 2): _TMP_FIXTURE_REASON,
    ('bin', 'unimatrix-peer-router.py', 'log', 'os.replace', "os.replace(self.log_path, self.log_path + '.1')", 1): _MACHINE_LOCAL_STATE_REASON,
    ('bin', 'unimatrix-peer-router.py', '_release_stale_claim', 'os.replace', 'os.replace(claimed, path)', 1): _MACHINE_LOCAL_STATE_REASON,
    ('bin', 'unimatrix-peer-router.py', '_spool_move', 'os.replace', 'os.replace(path.with_suffix(src), path.with_suffix(dst))', 1): _MACHINE_LOCAL_STATE_REASON,
    ('bin', 'tests/test_unimatrix_vibe_delivery_status.py', 'test_receipt_index_rebuilds_after_shrink_and_replacement', 'Path.replace', 'replacement.replace(path)', 1): _TMP_FIXTURE_REASON,
    ('bin', 'unimatrix-codex-hook-mcp.py', 'record_cause', 'Path.replace', "path.replace(path.with_suffix('.jsonl.1'))", 1): _MACHINE_LOCAL_STATE_REASON,
    ('bin', 'unimatrix-host-guard.py', '_record_allow', 'Path.replace', "path.replace(path.with_suffix('.jsonl.1'))", 1): _MACHINE_LOCAL_STATE_REASON,
    ('bin', 'unimatrix-peer-router.py', '_flush_held', 'os.replace', "os.replace(self._held_spool_path(m['id']), self._held_spool_path(m['id']).with_suffix('.flushed'))", 1): _MACHINE_LOCAL_STATE_REASON,
    ('coordinator_core', 'agent_pipe/bridge.py', '_append_log_line', 'os.replace', "os.replace(path, path.with_name(path.name + '.1'))", 1): _MACHINE_LOCAL_STATE_REASON,
    ('coordinator_core', 'agent_pipe/bridge.py', '_hold_notice', 'Path.replace', 'merged.replace(path)', 1): _MACHINE_LOCAL_STATE_REASON,
    ('coordinator_core', 'agent_pipe/bridge.py', '_hold_notice', 'Path.replace', 'path.replace(merged)', 1): _MACHINE_LOCAL_STATE_REASON,
    ('coordinator_core', 'agent_pipe/codex_held_spool.py', '_move', 'os.replace', 'os.replace(path, dst)', 1): _MACHINE_LOCAL_STATE_REASON,
    ('coordinator_core', 'ask_spool/record.py', '_retire_minted', 'os.rename', 'os.rename(src, dst)', 1): _MACHINE_LOCAL_STATE_REASON,
    ('coordinator_core', 'benchmarks/record_corpus.py', '_move', 'os.rename', 'os.rename(src, dst)', 1): "moves the benchmark's own corpus copies between its temp workdir and a throwaway case repo; no session can claim them",
    ('coordinator_core', 'bash_guards/guard_heavy_command_admission.py', '_append_log', 'Path.replace', "path.replace(path.with_name(path.name + '.1'))", 1): _MACHINE_LOCAL_STATE_REASON,
    ('coordinator_core', 'hooks/tests/test_submit_engine_ask_overrun_minted_spool.py', '_seed_minted', 'os.rename', 'os.rename(record.entry_path(str(root), spool_id), record.entry_path(str(root), spool_id, record.MINTED_SUFFIX))', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'hooks/tests/test_submit_engine_ask_overrun_minted_spool.py', 'test_stalled_spool_write_without_a_tool_use_id_still_names_the_minted_run_ids', 'os.rename', 'os.rename(record.entry_path(str(repo), spool_id), record.entry_path(str(repo), spool_id, record.MINTED_SUFFIX))', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/dispatch_emit/tests/test_halt_pauses.py', 'test_an_archived_sizing_is_not_missing', 'Path.replace', '(repo / REL).replace(archived)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'percolate/shadow_store.py', 'adopt', 'os.replace', 'os.replace(source, entry)', 1): 'adopts an extracted (or staged-copy) shadow tree as its keyed store entry; both ends sit in the percolate shadow store, a machine-local cache outside the worktree, never a claimable work path',
    ('coordinator_core', 'ops/dispatch_emit/tests/test_halt_pauses.py', 'test_an_archived_sizing_is_found_by_its_month_folder_without_a_walk', 'Path.replace', '(repo / REL).replace(archived)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'percolate/shadow_store.py', '_acquire_claim', 'os.replace', 'os.replace(path, aside)', 1): 'sets a stale claim file aside inside the percolate shadow store root, a machine-local cache outside the worktree, never a claimable work path',
    ('bin', '_unimatrix/adapters/grok.py', '_evict_stale_wake_marker', 'os.rename', 'os.rename(marker, aside)', 1): _MACHINE_LOCAL_STATE_REASON,
    ('coordinator_core', 'warm/telemetry.py', 'record_internal_error', 'os.replace', "os.replace(path, path.with_name(path.name + '.1'))", 1): _MACHINE_LOCAL_STATE_REASON,
    ('coordinator_core', 'ops/tests/test_records_query_month_trees.py', 'test_flat_sharded_and_moved_records_listed_once', 'Path.rename', "(base / f'2026-01-03-moved{suffix}').rename(base / '2026-01' / f'2026-01-03-moved{suffix}')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'warm/tests/test_safe_commit_kill_reconcile.py', 'test_an_unreadable_repo_is_inconclusive_not_not_committed', 'Path.rename', 'repo.rename(moved)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'hooks/postuse_rag_abort_banner.py', '_append_row', 'os.replace', "os.replace(path, path.with_name(path.name + '.old'))", 1): _MACHINE_LOCAL_STATE_REASON,
    ('coordinator_core', 'ops/fleet/tests/test_scratch_hygiene_plan.py', 'test_run_plan_state_reads_a_record_kept_only_in_scratch', 'Path.rename', "(repo / 'state' / 'warp' / _PLAN_RUN).rename(repo / 'scratch' / 'warp' / 'moved')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/review_mint/tests/test_supersede.py', 'test_numbering_continues_across_month_directories', 'Path.rename', '(root / first).rename(old)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'tests/test_locked_write_key_stability.py', 'replace', 'os.replace', 'os.replace(fresh, target)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'tests/test_locked_write_key_stability.py', 'test_key_is_the_same_before_during_and_after_missing_or_replaced', 'os.replace', 'os.replace(fresh, target)', 1): _TMP_FIXTURE_REASON,
    # --- C1: relocate_touched_path IS the move; seeded first, per the plan ---
    ("coordinator_core", "session/scope.py", "relocate_touched_path", "shutil.move", "shutil.move(src_abs, dst_abs)", 1):
        "relocate_touched_path's own shutil.move -- this function IS the "
        "re-declare-then-move mechanism the rest of this allow-list migrates "
        "onto (plan C1)",

    # --- Deletes by tombstone: a delete, not a relocation ---
    ("coordinator_core", "ops/scratch_delete.py", "delete_declared", "os.rename", "os.rename(target, tomb / f'{target.name}-{time.time_ns()}')", 1):
        "scratch_delete.delete_declared's tombstone os.rename is a delete, "
        "not a relocation: the tombstone holds no session work, so "
        "relocate_touched_path is the wrong tool. The source is always under "
        "scratch/ and never in the git index (admit refuses outside-scratch "
        "and indexed paths), so a stale claim strands nothing a commit could "
        "carry.",

    # --- Fail-open fallbacks the plan added: deliberate raw call taken only ---
    # --- when the session engine / relocate_touched_path is unreachable.   ---
    ("coordinator_core", "percolate/rewrite_basename.py", "_do_rename", "Path.rename", "old_path.rename(new_path)", 1):
        "rewrite_basename._do_rename's fail-open fallback -- tries "
        "relocate_touched_path first, falls back to a plain Path.rename only "
        "if the helper or session_id is unavailable, or the helper call "
        "itself raises; a rename this module is already committed to "
        "performing must not fail on a claim-bookkeeping nicety",
    ("bin", "workweek-complete-close.py", "_relocate_or_move", "shutil.move", "shutil.move(str(src), str(dst))", 1):
        "workweek-complete-close._relocate_or_move's fail-open fallback -- "
        "tries relocate_touched_path first, falls back to a plain "
        "shutil.move; an archive that ran is better than one that failed on "
        "bookkeeping",
    ("coordinator_core", "ops/priority_drain.py", "_plain_rename", "Path.rename", "path.rename(dest)", 1):
        "priority_drain._move's fail-open fallback -- tries "
        "relocate_touched_path first (most drains have no live claim to "
        "restate anyway), falls back to a plain Path.rename",
    ("coordinator_core", "ops/migrate_cross_repo_layout.py", "_move_one", "shutil.move", "shutil.move(src, dst)", 1):
        "_move_one's fail-open fallback for the untracked branch (plan C5d) "
        "-- tries relocate_touched_path first when a session id resolved, "
        "falls back to a plain shutil.move when session_id is empty/"
        "unresolvable (could hold no claim) or the helper's own internal "
        "bookkeeping raises; a migration step already committed to moving "
        "the file must not fail, or behave differently, on a claim-"
        "bookkeeping nicety -- same pattern as the priority_drain.py and "
        "rewrite_basename.py entries above",

    # --- The characterization test: a raw move ON PURPOSE, to document the ---
    # --- exact pre-fix stranded shape this whole plan exists to close.     ---
    ("coordinator_core", "session/tests/test_claims.py", "test_raw_shutil_move_strands_the_new_path_unclaimed", "shutil.move", "shutil.move(str(Path(repo) / 'a.py'), str(Path(repo) / 'b.py'))", 1):
        "characterization test for the pre-fix stranded shape (plan C2) -- "
        "uses a raw shutil.move ON PURPOSE so the test documents what a raw "
        "move does (A stays claimed, B reads 'untouched by this session'); "
        "allow-listing it is mandatory, not an oversight -- this guard must "
        "not break the test that proves why it exists",
    ("coordinator_core", "tests/test_no_live_inbox_writes_from_suite.py", "test_a_test_originated_rename_into_a_live_root_is_flagged", "Path.rename", "src.rename(root / 'moved-memo.md')", 1):
        "NOTHING TO STRAND: a raw rename ON PURPOSE between two tmp_path "
        "locations, to prove the live-inbox suite guard flags a rename into "
        "a live root; no session claim exists on either path and routing "
        "through relocate_touched_path would defeat what the test exercises",
    ("coordinator_core", "baton_assemble/tests/test_plan_stamp_carry.py", "test_governing_plan_follows_a_plan_archived_out_from_under_the_session", "Path.rename", "(repo / plan_rel).rename(repo / archived_rel)", 1):
        "NOTHING TO STRAND: the moved path carries no T-claim. This fixture "
        "writes the plan with `_write_artifact` and claims it with "
        "`session_claims.claim_plan` -- a PLAN claim, keyed by slug -- and "
        "never touch-claims it. `relocate_touched_path` re-declares T-claims "
        "only, so on this path it would be a plain `shutil.move` with the "
        "bookkeeping arm inert. Same class as the atomic tmp->final entries "
        "below, which are allow-listed on exactly this ground, and as the "
        "characterization entry above: a raw move on purpose. "
        "AN EARLIER VERSION OF THIS ENTRY GAVE THE WRONG REASON -- that the "
        "helper 'would re-declare the claim onto the destination' and defeat "
        "the test. It would not: `claimed_plan._resolve_plan_slug_path`'s own "
        "docstring says the claim store records a SLUG, never a location, and "
        "resolves the path fresh from disk each call, so no claim anywhere "
        "names a location to go stale. Corrected 2026-09-01 by "
        "agent-klabauter-c0 after a review-integrator caught it; a "
        "code-reviewer had endorsed the wrong reason. Recorded rather than "
        "silently rewritten because an allow-list entry is only as good as "
        "its reason -- a plausible wrong one is what makes the next reader "
        "re-derive or 'fix' it. Landed red at `12a77cd37d`; allow-listed "
        "rather than migrated, because the call site is correct",

    # --- C3's no-strand classification: rotations, .git-subtree moves and  ---
    # --- external-tree publishes, where the source is not a claimable path. ---
    ("coordinator_core", "ops/review_reverify.py", "review_reverify", "os.replace", "os.replace(target, dest)", 1): "revert's never-unlink move-aside of a review-created path to `<snapshot>/removed/<rel>`: dest is machinery space under the snapshot share dir, not claimable, so no T-claim should follow it; the source is re-declared via declare_write(target) right after",
    ("coordinator_core", "bash_guards/block_subagent_destructive_action.py", "_rotate_fail_open_log_if_oversized", "os.replace", "os.replace(log_path, log_path.with_name(f'{log_path.name}.1'))", 1): "generation rotation of this guard's OWN fail-open log: live file -> `.1`, both under the guard's log dir, never a claimable working-tree path",
    ("coordinator_core", "bash_guards/block_subagent_destructive_action.py", "_rotate_fail_open_log_if_oversized", "os.replace", "os.replace(src, dst)", 1): "same rotation, the `.N` -> `.N+1` shift ahead of it; identical reasoning to the entry above",
    ("coordinator_core", "launch_records.py", "migrate_flat_records", "os.replace", "os.replace(src, dest)", 1): "moves a workflow launch record from the flat <managed temp>/workflow-run-<session>-<task>.json name into <managed temp>/workflow-runs/<session>/; both ends sit in the OS temp dir, outside every repo and claimable space, and the move is skipped when dest exists (ask-20261102T051316-eee780)",
    ("coordinator_core", "install/door_install.py", "_replace_possibly_running_image", "os.replace", "os.replace(displaced, dest)", 1): "the rollback leg of the displacement above; same installed-image reasoning",
    ("coordinator_core", "group_em/gem_home.py", "migrate_legacy_home", "os.rename", "os.rename(legacy, target)", 1): "renames the machine-local group-em home dir `<settings-home>/general-work` -> `group-em`; the home is never inside a checkout (inside_checkout refuses it first), so no session claims a path under it and nothing claimable moves",
    ("coordinator_core", "ops/ceremony/tail_ops.py", "cs_archive", "shutil.move", "shutil.move(str(sdir), str(archive_dir))", 1): "source lives inside the .git subtree, explicitly outside claimable space (cs_archive)",
    ("coordinator_core", "ops/session/reap.py", "_reap_stale_sessions", "Path.rename", "sdir.rename(archive_dest)", 1): "source lives under the .git/ subtree, categorically outside claimable space (_reap_stale_sessions)",
    ("coordinator_core", "ops/session/reap.py", "_reap_stale_agents", "Path.rename", "adir.rename(archive_dest)", 1): "source lives under the .git/ subtree, categorically outside claimable space (_reap_stale_agents)",
    ("coordinator_core", "session/scope.py", "archive", "shutil.move", "shutil.move(sdir, archive_dir)", 1): "archive(): source lives under the .git/ subtree, categorically outside claimable space",
    ("coordinator_core", "ops/repo_scratch_sweep.py", "_held_probe", "os.rename", "os.rename(path, tomb)", 1): "Windows hold probe: renames an unclaimable scratch path to a tombstone to see whether a handle holds it, then straight back; no net relocation",
    ("coordinator_core", "ops/repo_scratch_sweep.py", "_held_probe", "os.rename", "os.rename(tomb, path)", 1): "the return leg of the hold probe above; same no-net-relocation reasoning",
    ("coordinator_core", "warm/dispatch_ack.py", "_sweep_legacy", "os.replace", "os.replace(entry.path, target)", 1): "moves a legacy flat engine-state journal entry into its day bucket; machinery state under the engine's own journal dir, never a claimable work path",
    ("coordinator_core", "warm/tests/test_dispatch_ack_land_record.py", "test_prune_sweeps_old_land_records", "Path.replace", "path.replace(expired / path.name)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "warm/tests/test_minus_32004_after_commit_reports_outcome.py", "test_prune_drops_only_entries_older_than_the_retention", "Path.replace", "stale.replace(expired / stale.name)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "git/ref_lock.py", "_claim_owner", "os.replace", "os.replace(owner, claimed)", 1): "claims a stale ref-lock owner sidecar by renaming it to a pid-suffixed sibling so one recoverer wins; lives under .git/, categorically outside claimable space",
    ("coordinator_core", "git/ref_lock.py", "_resolve_lock", "os.replace", "os.replace(lock, dest)", 1): "moves a stale `<ref>.lock` into the .git recovery dir; source and destination both under .git/, never a claimable work path",
    ("coordinator_core", "git/ref_lock.py", "_resolve_lock", "os.replace", "os.replace(lock, gitdir / ref)", 1): "completes an interrupted ref update by renaming its lock onto the ref under .git/, which is git's own commit step, not a work-path relocation",
    ("coordinator_core", "warm/server.py", "_claim_stall_episode", "os.replace", "os.replace(marker, retired)", 1): "engine-state stall-episode marker retired before unlink; machinery path under the engine's own state dir, never claimable",
    ("coordinator_core", "publish/time_transform.py", "rename_codename_basenames", "Path.rename", "old_path.rename(new_path)", 1): "rename_codename_basenames operates on the meta-repo/publish-repo trees, neither of which is this worktree -- normalize_touch_path returns None, no claim expressible; also invoked out-of-process via a CLI trampoline",

    # --- C3's no-strand: pytest tmp_path fixtures resolve outside the real ---
    # --- worktree of this process, so nothing there is claimable.           ---
    ("coordinator_core", "ops/test_bootstrap_repo.py", "test_resolve_scaffold_manifest_root_rung_one_miss_rung_two_hit", "os.replace", "os.replace(os.path.join(fallback_root, name), content_root / 'coordinator' / name)", 1): "source resolves inside an isolated pytest tmp_path fixture tree, never the process's real worktree",
    ("coordinator_core", "ops/test_research_dir_restructure.py", "test_crash_between_renames_rerun_completes_pending_step", "Path.rename", "result_md.rename(run / 'synthesis.md')", 1): "fixture-simulated worktree lives under pytest tmp_path, not the real worktree of this process",

    # --- Category 4: additional test fixtures the plan's C3 table did not ---
    # --- enumerate, found by this guard's own scan -- same pytest         ---
    # --- tmp_path reasoning as the three sites above, reported explicitly ---
    # --- rather than silently folded in.                                  ---
    ("coordinator_core", "distill/tests/test_harvest_debt.py", "test_renamed_away_log_fails_loud", "Path.rename", "log_path.rename(renamed_path)", 1): "test_renamed_away_log_fails_loud: log_path.rename under pytest tmp_path -- not the process's real worktree, and the test's own point is to assert FAIL-LOUD on a renamed-away log, not to exercise touch-claim bookkeeping",
    ("coordinator_core", "ops/emit/tests/test_ac_priority_spinoff_wall.py", "test_resolution_unchanged_when_explicit_ancestor_archives", "shutil.move", "shutil.move(str(live_handoffs / 'ancestor.md'), str(archive_dir / 'ancestor.md'))", 1): "shutil.move under pytest tmp_path, simulating a real archival git-mv shape for a fixture handoff file -- fixture tree, not the process's real worktree",
    ("coordinator_core", "session/tests/test_liveness.py", "test_archived_sid_absent_from_map_reads_unknown_and_not_live", "Path.rename", "sdir.rename(archive_dir / 'was-live-2026-08-03')", 1): "sdir.rename under pytest tmp_path fixture repo, simulating session archival -- not the process's real worktree",
    ("coordinator_core", "tests/test_dag_git_path_ever_tracked_cache.py", "test_renamed_path_present_in_widened_cache", "Path.rename", "(root / 'state/handoffs/old-name.md').rename(root / 'state/handoffs/new-name.md')", 1): "rename under pytest tmp_path fixture repo, exercising git rename-detection cache behaviour -- not the process's real worktree",
    ("coordinator_core", "tests/test_dag_git_path_ever_tracked_cache.py", "test_widened_cache_short_circuits_the_per_path_fallback_spawn", "Path.rename", "(root / 'state/handoffs/old-name.md').rename(root / 'state/handoffs/new-name.md')", 1): "same fixture-repo rename, second test in the same class -- not the process's real worktree",

    # --- These two os.rename calls are DIRECTORY relocations, migrated onto ---
    # --- restate_touched_tree immediately ahead of the rename (Part B of   ---
    # --- the same diff that landed this allow-list) -- no longer the      ---
    # --- unmigrated forward-work residual an earlier draft of this entry  ---
    # --- described. Allow-listed here (rather than requiring the guard to ---
    # --- special-case restate_touched_tree call sequencing) because the   ---
    # --- guard is a static AST scan of the relocation call alone; it has  ---
    # --- no way to verify a *preceding* restatement call covers it.       ---
    ("coordinator_core", "ops/research_archive_workdir.py", "_archive_workdir_sync", "os.rename", "os.rename(src, dest)", 1):
        "_archive_workdir_sync direct-rename leg -- relocates a real, "
        "populated working DIRECTORY inside the worktree; "
        "restate_touched_tree(session_id, str(src), str(dest), cwd=...) runs "
        "immediately before this os.rename (see the function body), "
        "re-declaring every claim nested under src onto its post-move path "
        "under dest -- this is the directory-aware relocation, not the "
        "residual that used to be forward work",
    ("coordinator_core", "ops/research_dir_restructure.py", "_restructure_sync", "os.rename", "os.rename(src, dest)", 1):
        "_restructure_sync's os.rename(src, dest) for the paper_trail "
        "(directory) step -- restate_touched_tree(session_id, str(src), "
        "str(dest), cwd=cwd) runs immediately before this os.rename, "
        "re-declaring claims nested under src onto dest; the sibling "
        "dated_result (file) step is covered by restate_touched_path instead "
        "-- same pairing, not the unmigrated residual an earlier draft of "
        "this entry described",

    # --- coordinator/bin no-strand sites (external-destination trees      ---
    # --- outside this worktree entirely).                                 ---
    ("bin", "refresh-plugin-live-install.py", "_replace_restore", "Path.rename", "staging.rename(live_path)", 1): "live_path resolves under the plugin plugins_dir (the CLI's live plugin-install tree), outside this worktree -- not claimable by touch() in this process",
    # 2026-09-06: the seven raw `os.rename` calls that used to sit directly in
    # `_swap_publish_staging_into_dest` (4) and `_swap_publish_staging_entry`
    # (3) are gone -- every one of them now goes through the shared
    # `_rename_with_retry(src, dst)` primitive (the PM-ruling-reopened Windows
    # contention retry), so the module holds exactly ONE raw `os.rename`, in
    # that primitive. Both former groups' entries are removed rather than
    # re-keyed: there is no call left in either function to key. The single
    # surviving entry below covers the primitive on behalf of all seven
    # callers, whose paths every one of the removed reasons described.
    ("bin", "unimatrix-install.py", "_mint", "os.replace", "os.replace(part, priv if part == side[0] else Path(str(priv) + '.pub'))", 1):
        "swaps a freshly minted Unimatrix key pair from its '.new' sibling over the superseded key under ~/.ssh before the old item is deleted; "
        "machine-local credential files outside the worktree, never a T-claimed work path",
    ("bin", "unimatrix-autolink.py", "retire_non_targets", "os.replace", "os.replace(path, Path(sdir) / 'retired' / Path(path).name)", 1):
        "moves an autolink supervisor record into the 'retired' subdir of the engine's own autolink state dir; "
        "machinery state, never a claimable work path",
    ("bin", "publish.py", "_rename_with_retry", "os.rename", "os.rename(src, dst)", 1):
        "the ONE raw os.rename left in publish.py -- the retry primitive every "
        "publish-swap rename now funnels through (`_swap_publish_staging_into_"
        "dest`'s dest_dir->prior_backup, staging_dir->dest_dir, prior_backup->"
        "dest_dir recovery and prior_backup/.git->dest_dir/.git legs, and "
        "`_swap_publish_staging_entry`'s per-entry aside/restore/install legs). "
        "Every caller's src and dst resolve under the external sibling-repo "
        "publish DESTINATION or its same-parent staging/backup siblings "
        "(`tempfile.mkdtemp(dir=dest_dir.parent)`), never this worktree, so "
        "`normalize_touch_path` expresses no claim on either operand and there "
        "is nothing for `relocate_touched_path` to restate -- the same "
        "external-destination reasoning the seven removed per-call-site "
        "entries carried, now stated once at the site that actually renames. "
        "The function is a private module-level primitive with no callers "
        "outside those two swap functions (verified 2026-09-06), so this entry "
        "cannot silently widen to cover a worktree path later without the "
        "guard's own group-membership check firing on a new caller's site.",
    # The root-dest branch's own entry (`_swap_publish_staging_entry`,
    # os.replace(staging_entry, dest_entry)) is gone: DR-445's 2026-09-29
    # rewrite retired the whole per-row rename-based swap (`_swap_publish_
    # staging_into_dest`/`_root`/`_entry`) in favour of a git-native
    # commit-in-throwaway + fetch + `merge --ff-only` (or, for the
    # `--no-commit` leg, a direct throwaway-sourced file apply) -- there is
    # no longer a call at that site to key.

    # --- Category 4: sites the plan's C3 table does not cover, found by  ---
    # --- this guard's own scan and classified here against the same      ---
    # --- source-side discriminator C3 used. Reported explicitly in the   ---
    # --- C6 execution report -- not silently added.                      ---
    ("coordinator_core", "async_hook_status.py", "surface_and_clear", "Path.rename", "marker_path.rename(claimed)", 1): "surface_and_clear's atomic claim-rename: marker_path (a .cache marker file outside the worktree) is renamed to an immediately-consumed '.claimed.<pid>' sibling then unlinked -- ephemeral bookkeeping file, never touch()-claimed",
    ("coordinator_core", "claims_emit.py", "_write_atomic_pair", "os.replace", "os.replace(claims_path, backup_claims)", 1): "_write_atomic_pair: os.replace(claims_path, backup_claims) -- moves a pre-existing destination aside to its own temp backup before the real write; backup is never itself claimed",
    ("coordinator_core", "claims_emit.py", "_write_atomic_pair", "os.replace", "os.replace(meta_path, backup_meta)", 1): "_write_atomic_pair: os.replace(meta_path, backup_meta) -- same backup-aside pattern",
    ("coordinator_core", "claims_emit.py", "_write_atomic_pair", "os.replace", "os.replace(backup_claims, claims_path)", 1): "_write_atomic_pair's unwind: os.replace(backup_claims, claims_path) restores the pre-existing file back to where it always was -- not a relocation, a revert",
    ("coordinator_core", "claims_emit.py", "_write_atomic_pair", "os.replace", "os.replace(backup_meta, meta_path)", 1): "_write_atomic_pair's unwind: os.replace(backup_meta, meta_path) restores the pre-existing file back to where it always was -- not a relocation, a revert",
    # locked_rmw's own former entry here (os.replace(tmp_path, str(target_path)))
    # is gone: locked_rmw now delegates its atomic replace to
    # replace_with_retry() (Windows sharing-violation retry wrapper) rather
    # than calling os.replace directly -- see that function's own entry below.
    ("coordinator_core", "ops/fleet/_common.py", "archive_and_commit_sync", "Path.rename", "m.dst.rename(m.src)", 1): "archive_and_commit_sync: m.dst.rename(m.src) reverses a stage (git add) that landed on disk before the index update failed -- restores content to the ORIGINAL path, so any pre-existing claim on src (the restored destination) stays correctly attributed; this is an undo, not a forward relocation. Loop var renamed move->m, same call this entry always covered.",
    ("coordinator_core", "ops/fleet/_common.py", "archive_and_commit_sync", "Path.rename", "move.dst.rename(move.src)", 1): "archive_and_commit_sync: move.dst.rename(move.src) reverses ALL acted renames after a failed batch commit -- same undo-to-original-path reasoning as the m.dst.rename(m.src) entry above. Ordinal reset to 1: the sibling stage-failure reversal above now uses a differently-named loop var (m), so this is the only remaining call with this exact source text.",

    # --- Category 5 (R6): sites the plan's C3 sweep never saw -- added to  ---
    # --- the tree after the sweep (or after the allow-list was last       ---
    # --- regenerated) and only surfaced once the Windows separator bug    ---
    # --- (fixed above, see `_scan_root`'s `rel = path.relative_to(root).  ---
    # --- as_posix()`) stopped masking every subdirectory finding. Same    ---
    # --- source-side discriminator as Category 4 above; none are hazards.---
    # test_publish_swap_preserves_dest_git.py's own three entries here are
    # gone: that whole file was deleted (2026-09-29, DR-445's swap rewrite)
    # along with the `_swap_publish_staging_into_dest` whole-tree branch it
    # regression-tested.
    ("coordinator_core", "ops/reap_orphaned_agent_dirs.py", "_archive_candidate", "Path.rename", "agent_dir.rename(archive_dest)", 1): "agent_dir lives under .git/coordinator-sessions/.agents/, categorically outside claimable space -- same reasoning as session/reap.py's already-allowlisted _reap_stale_agents entry, which this function deliberately mirrors",
    ("coordinator_core", "ops/test_assert_no_dangling_plan_backlinks.py", "test_archive_round_trip_id_citation_survives_and_gate_stays_clean", "os.rename", "os.rename(os.path.join(root, plan_rel), os.path.join(root, dest_rel))", 1): "test fixture: root resolves under pytest tmp_path -- not the process's real worktree",
    ("coordinator_core", "ops/tests/test_deliverable_equivalence.py", "test_seed_zero_write_guard_negative_control_replace", "os.replace", "os.replace(src, violating_dst)", 1): "negative-control test: os.replace is monkeypatched to assert it never reaches an archive/ path, then deliberately called once under pytest tmp_path to prove the guard fires -- not a real relocation, the guard's own probe",
    ("coordinator_core", "session/claims.py", "relocate_artifact_claim", "os.replace", "os.replace(old_claim_dir, new_claim_dir)", 1): "THE sanctioned entrypoint for relocating a claim DIRECTORY (a physical mkdir lock under <base>/<class>-claims/) alongside an artifact rename -- parallel purpose to relocate_touched_path but a different claim mechanism (directory move, not an appended touch-claim event); this IS the re-declare-then-move helper for this claim type",
    ("coordinator_core", "session/scope.py", "_drop_owned_agent_dirs", "os.rename", "os.rename(agent_dir, archive_dest)", 1): "agent_dir lives under .git/coordinator-sessions/.agents/, categorically outside claimable space -- same reasoning as this module's own already-allowlisted archive() entry",
    ("coordinator_core", "tests/test_locked_write_held_lock.py", "test_git_dir_rename_succeeds_when_lock_sidecar_is_outside_it", "os.rename", "os.rename(str(renamed_repo / '.git'), str(staging / '.git'))", 1): "test fixture: renamed_repo/staging both resolve under pytest tmp_path -- not the process's real worktree",

    # --- 2026-08-19: sites that landed after this allow-list was last
    # --- curated. All classified no-strand (git-internal telemetry sinks
    # --- and machine-managed notice files).
    ('coordinator_core', 'ops/tests/test_peer_notice_channel.py', 'test_delivered_notice_excluded_from_unread', 'Path.replace', 'notice_path.replace(delivered_dir / notice_path.name)', 1):
        "test fixture -- moves a notice into .delivered/ to set up the "
        "excluded-from-unread assertion; a fixture arranging its own tmp "
        "corpus has no claim to strand",
    ('coordinator_core', 'telemetry/log_rotation.py', '_run_chain', 'os.replace', 'os.replace(sink, _generation_path(sink, 1))', 1):
        "log-generation cascade under .git/coordinator-sessions/logs/ -- "
        "git-internal telemetry sinks, never a tracked repo path, so no "
        "T-claim can exist on either operand; this also runs on the "
        "op-latency hot path, where re-entering the session engine per "
        "rotation is exactly the amplification this repo's cost doctrine "
        "forbids",
    ('coordinator_core', 'telemetry/log_rotation.py', '_run_chain', 'os.replace', 'os.replace(src, dst)', 1):
        "log-generation cascade under .git/coordinator-sessions/logs/ -- "
        "git-internal telemetry sinks, never a tracked repo path, so no "
        "T-claim can exist on either operand; this also runs on the "
        "op-latency hot path, where re-entering the session engine per "
        "rotation is exactly the amplification this repo's cost doctrine "
        "forbids",
    ('coordinator_core', 'write_guards/nudge_peer_notice_unread.py', '_deliver', 'Path.replace', 'path.replace(delivered_dir / path.name)', 1):
        "machine-managed notice sink moved into .delivered/ from inside a "
        "PreToolUse hook -- the notice is written by peer_notice.send and "
        "consumed by this guard, never touched by an EM session, so there "
        "is no claim to restate; and this runs on the hook hot path where "
        "pulling in the session engine is the cost the guard chain is built "
        "to avoid. The move is already fully fail-open (OSError swallowed) "
        "so a bookkeeping failure could not surface here anyway",

    # --- Sites read individually at their own call site.

    # This one moves real repo
    # content. It is allow-listed because it already does the right thing --
    # `relocate_touched_path` is its PRIMARY path and carries the T-claim from
    # src to dst; this `shutil.move` is the documented fallback taken only when
    # no session id resolved or the relocate raised, and the enclosing helper's
    # own docstring states why a migration step already committed to moving a
    # file must not fail on a claim-bookkeeping nicety. `git add rel_dst` plus
    # a `declare_write(dst)` follow both branches.
    ("coordinator_core", "ops/migrate_cross_repo_layout.py", "_move_batch", "shutil.move", "shutil.move(src, dst)", 1):
        "fallback arm only; relocate_touched_path is the primary path and carries the claim",
    ("coordinator_core", "locked_write.py", "replace_with_retry", "os.replace", "os.replace(tmp_path, target)", 1):
        "atomic tmp->final rename (Windows sharing-violation bounded retry); "
        "temp source never claimed -- locked_rmw's own former direct-replace "
        "entry now delegates here",
    ("coordinator_core", "ops/fleet/_common.py", "archive_and_commit_sync", "os.replace", "os.replace(str(move.src), str(move.dst))", 1):
        "F-5 archival-mover rebuild (2026-08-21, git_objects.py"
        "-> 209x faster than per-item `git mv`): relocates already-shipped/"
        "terminal handoff files, closed-out artifacts with no live session "
        "touch-claim by construction, not files an agent is actively "
        "editing this session -- same 'archive that ran beats one that "
        "failed on bookkeeping' spirit as this file's fail-open fallback "
        "entries above, and this path is a bulk background sweep with no "
        "session_id in scope to restate a claim onto anyway",
    ("coordinator_core", "ops/fleet/archive_terminal_handoffs.py", "apply_sweep", "os.replace", "os.replace(str(move.src), str(move.dst))", 1):
        "same F-5 archival-mover shape as archive_and_commit's own entry "
        "above -- pre-planned moves of already-terminal handoff files, no "
        "session_id in scope",
    ("coordinator_core", "ops/fleet/memo_reconcile_outbox.py", "_reconcile", "os.replace", "os.replace(path, target)", 1):
        "reconciles an already-sent outbox memo into .sent/ -- a closed-out "
        "artifact, not a session-touched worktree source path; batch "
        "reconcile sweep with no session_id in scope. NOTE (2026-08-27): the "
        "'no session_id in scope' half of this rationale is why the move is "
        "exempt from relocate_touched_path, NOT a finding that the result "
        "cannot be claimed -- the handler declares both ends of every move "
        "through ipc.py's _SCOPE_TOUCH_PATHS_KEY, which resolves session "
        "identity at the dispatch layer rather than needing one here. Before "
        "that, every file this op landed in sent/ reached compute_scope as an "
        "orphan -- one of the four undeclared-op-output orphans in "
        "2026-08-27's scope-warnings.log.",
    ("coordinator_core", "session/touch_record.py", "_rotate_oversized", "os.replace", "os.replace(sink_path, rotated_path)", 1):
        "renames an oversized touch-record sink out of the way so the next "
        "append starts a fresh file at the same path -- the sink itself is "
        "the session engine's own bookkeeping substrate, not a "
        "session-touched worktree source path",
    ("coordinator_core", "subagent_sandbox/tests/test_engine.py", "_archive_session", "Path.rename", "(sessions_base / em_session_id).rename(dest)", 1):
        "test fixture helper reproducing the session-archival cadence's own "
        "on-disk rename directly, to set up fixture state for tests of "
        "downstream readers -- not exercising relocate_touched_path by "
        "design, same shape as this file's other allow-listed test helpers",

    # --- Sites that landed after the last curation; all classified no-strand. ---
    ("coordinator_core", "install/engine_interpreter.py", "ensure", "os.replace", "os.replace(site, retired)", 1):
        "displaces the superseded engine-site dir to a pid-suffixed sibling before the staged build is swapped in; "
        "machine-local engine install tree under the settings home, never a T-claimed work path",
    ("coordinator_core", "install/engine_interpreter.py", "ensure", "os.replace", "os.replace(staging, site)", 1):
        "publishes the fully built engine-site staging sibling over the site dir only after the install succeeded; "
        "machine-local engine install tree under the settings home, never a T-claimed work path",
    ("coordinator_core", "orientation/regenerate_cache.py", "_reclaim", "os.rename", "os.rename(self._dir, aside)", 1):
        "stale-lock reclaim: moves the orientation cache's own lock directory aside so exactly one reclaimer wins; "
        "cache lock machinery, never a claimable work path",
    ("coordinator_core", "orientation/regenerate_cache.py", "_reclaim", "os.rename", "os.rename(aside, self._dir)", 1):
        "the put-back leg of the reclaim above, restoring a live holder's lock dir to its original path; an undo, not a relocation",
    ("coordinator_core", "housekeeping/tests/test_handoff_layout.py", "_apply", "shutil.move", "shutil.move(str(root / m.src), str(dst))", 1):
        _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/dispatch_emit/tests/test_grind_bookkeep.py", "close", "Path.replace", "(repo / ROW).replace(repo / ARCHIVE)", 1):
        "test fixture: stub close op archives a row file inside its tmp_path repo -- outside any session's claimable space",
    ("coordinator_core", "ops/tests/test_plan_readiness_verdict.py", "test_a_plan_moved_mid_blitz_is_judged_and_spine_read_on_its_new_path", "Path.rename", "(tmp_path / REL).rename(moved)", 1):
        _TMP_FIXTURE_REASON,

    # --- Re-keyed 2026-08-29 against the call sites that actually exist. ---
    # --- Same C3 discriminator as every entry above: was the SOURCE path  ---
    # --- claimable by a live session, or is it a closed-out artifact      ---
    # --- with no session in scope?                                        ---
    ("coordinator_core", "git/git_objects.py", "_replace_with_retry", "os.replace", "os.replace(src, dst)", 1):
        "atomic tmp->final; temp source never claimed. ONE entry where "
        "`write_object` and `cas_ref` each had their own: 7c5fba9b83 folded "
        "both call sites into this shared helper (os.replace plus a bounded "
        "retry on the Windows destination-open transient). Every caller still "
        "passes a freshly-written `.tmp<pid>` sibling as src, so the "
        "classification is unchanged -- only the number of call sites is.",
    ("coordinator_core", "atomic_replace.py", "_replace_with_retry", "os.replace", "os.replace(src, dst)", 1):
        "atomic tmp->final publish primitive (mkstemp sibling as src, never a "
        "claimable work path), same C3 classification as git/git_objects.py's "
        "helper above; gained a bounded Windows PermissionError retry, which "
        "moved the os.replace call into this helper.",
    ("coordinator_core", "ops/fleet/archive_actioned_memos.py", "apply_sweep", "os.replace", "os.replace(str(move.src), str(move.dst))", 1):
        "same F-5 archival-mover shape as archive_terminal_handoffs."
        "apply_sweep's own entry above, which this function's docstring "
        "names as its byte-identical sibling -- pre-planned moves of "
        "already-actioned memo files, closed-out artifacts rather than "
        "sources an agent is editing this session, and a bulk background "
        "sweep with no session_id in scope to restate a claim onto",
    ("coordinator_core", "tests/test_coverage_dag_archived_repo_root.py", "test_forked_from_resolves_before_and_after_the_origin_is_archived", "Path.rename", "origin.rename(archive_month / 'origin.md')", 1):
        "test fixture: `root = tmp_path`, so both ends of the rename resolve "
        "under pytest's synthetic tree, not the process's real worktree -- "
        "same reasoning as the other tmp_path fixture entries. The rename is "
        "the point of the test (it reproduces the archival move to prove a "
        "`forked_from` pointer survives it), so it cannot be migrated away.",

    # --- 2026-09-06 sweep: three sites that landed after the last curation. ---
    # --- Each read at its own call site, not matched to a rationale.        ---
    ("coordinator_core", "ops/fleet_residue_merge.py", "run", "shutil.move", "shutil.move(src, dst)", 1):
        "one-shot 2026-09-02 residue migration: moves machinery-bucket files "
        "from the OLD `state/<bucket>/` paths to the new "
        "`.coordinator-local/<bucket>/` root. A REAL forward relocation of a "
        "real worktree path, allow-listed on the defect this guard names "
        "rather than on 'temp source': the strand this guard exists to stop is "
        "a claimed file dropping out of the SAFE-COMMIT OFFER, and both ends "
        "are gitignored -- `git check-ignore` resolves all five source buckets "
        "(`state/{subagent-share,review-trail,ceremony,dispatch-briefs,"
        "plan-sidecars}/`, .gitignore:247,258-261) and the destination "
        "(`.coordinator-local/`, .gitignore:233). An ignored path is never in a "
        "commit offer at either location, so a stranded T-claim on one has no "
        "consequence to prevent. Two supporting facts, neither load-bearing "
        "alone: the corpus is machine-written machinery sidecars, not "
        "agent-authored source; and `repo` is a CLI argument naming ARBITRARY "
        "sibling repos, for which this process holds no session id to restate a "
        "claim against anyway. If a future edit points this op at a TRACKED "
        "bucket, the reason above stops holding and the site must migrate onto "
        "`relocate_touched_path` (with a fail-open, like "
        "`ops/migrate_cross_repo_layout._move_one`) -- the argument is the "
        "ignore status, not the op's name.",
    ("coordinator_core", "ops/tests/test_fleet_machinery_sweep.py", "rename_fn", "os.rename", "os.rename(src, dst)", 1):
        "test fixture: the local `rename_fn` injected into `_relocate_buckets` "
        "by `test_relocate_buckets_defers_on_existing_destination`, whose "
        "`root = str(tmp_path)` -- both operands resolve under pytest's "
        "synthetic tree, not the process's real worktree. The injection point "
        "is the production module's OWN seam: `fleet_machinery_sweep` refuses "
        "to define a second retry primitive and loads publish.py's "
        "`_rename_with_retry` instead (see `_load_rename_with_retry`), so this "
        "raw call exists only to let a test drive that seam without the retry "
        "loop. The sibling `rename_fn` in "
        "`test_relocate_buckets_records_permanent_oserror_as_deferred` raises "
        "instead of renaming and so is not a finding -- this is the only call "
        "in the group.",
    ('coordinator_core', 'git/tests/test_commit_refuses_staged_rollback.py', 'test_move_of_a_path_absent_at_depth_2_is_not_a_rollback', 'Path.replace', "(repo / 'live/s.yaml').replace(repo / 'archive/s.yaml')", 1): "test fixture: renames a tmp_path-scoped file it created, outside any session's claimable space",
    ('coordinator_core', 'hooks/support/next_move_ledger.py', 'drain_intake', 'os.replace', 'os.replace(path, draining)', 1): 'atomic tmp->final publish of a file this function just wrote; the target is machinery/scratch state, not a claimable work path',
    ('coordinator_core', 'ops/edit_live_hook.py', '_swap', 'os.replace', 'os.replace(scratch_path, hook_path)', 1): 'atomic tmp->final publish of a file this function just wrote; the target is machinery/scratch state, not a claimable work path',
    ('coordinator_core', 'ops/fleet/archive_plans.py', '_apply_untracked_sidecar_moves', 'os.replace', 'os.replace(str(done.dst), str(done.src))', 1): 'moves an untracked plan sidecar inside the archive ceremony and its rollback; the ceremony re-declares the claim through its own commit path',
    ('coordinator_core', 'ops/fleet/archive_plans.py', '_apply_untracked_sidecar_moves', 'os.replace', 'os.replace(str(move.src), str(move.dst))', 1): 'moves an untracked plan sidecar inside the archive ceremony and its rollback; the ceremony re-declares the claim through its own commit path',
    ('coordinator_core', 'ops/fleet/tests/test_archive_plans.py', '_fake_archive_and_commit', 'os.replace', 'os.replace(mv.src, mv.dst)', 1): "test fixture: renames a tmp_path-scoped file it created, outside any session's claimable space",
    ('coordinator_core', 'ops/fleet/tests/test_archive_plans.py', '_fake_archive_and_commit', 'os.replace', 'os.replace(mv.src, mv.dst)', 2): "test fixture: renames a tmp_path-scoped file it created, outside any session's claimable space",
    ('coordinator_core', 'ops/tests/test_distill_scope.py', 'test_memo_cohorts_follow_a_state_rooted_corpus', 'Path.rename', "(fixture_repo / 'cross-repo').rename(fixture_repo / 'state' / 'cross-repo')", 1): "test fixture: renames a tmp_path-scoped file it created, outside any session's claimable space",
    ('coordinator_core', 'backlog_grind_assemble/tests/test_grind_undo.py', 'test_tree_at_head_refused', 'Path.rename', "(repo / 'd').rename(repo / 'd_moved')", 1): "test fixture: renames a tmp_path-scoped file it created, outside any session's claimable space",
    ('coordinator_core', 'tests/test_no_live_inbox_writes_from_suite.py', 'test_a_test_originated_rename_into_a_live_root_is_flagged', 'Path.rename', "src.rename(root / 'moved-memo.md')", 1): "test fixture: renames a tmp_path-scoped draft into a tmp_path-scoped stand-in for a live inbox root, to prove the guard flags it -- outside any session's claimable space",
    ('coordinator_core', 'warm/http_hook_forwarder.py', '_replace_with_retry', 'os.replace', 'os.replace(tmp, self._path)', 1): 'atomic tmp->final publish of a file this function just wrote; the target is machinery/scratch state, not a claimable work path',

    # --- Sites that landed after the last curation, each read at its own ---
    # --- call site against the C3 source-side discriminator.              ---
    ("bin", "tests/test_percolate_round_removal_side_scoping.py", "test_stranded_root_swap_prior_names_no_removal", "Path.rename", "(repo_root / 'docs').rename(repo_root / 'docs.prior')", 1): _TMP_FIXTURE_REASON,
    ("bin", "tests/test_coordinator_doc_new_from_sizing.py", "test_edge_naming_archived_handoff_resolves_without_refusal", "Path.rename", "live.rename(archive / live.name)", 1): _TMP_FIXTURE_REASON,
    ("bin", "tests/test_unimatrix_queue_tail.py", "action", "os.replace", "os.replace(other, path)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "benchmarks/close_without_script_full_path.py", "build_fixture", "Path.rename", "(repo / script).rename(repo / SCRIPT)", 1): "benchmark fixture builder: renames a file inside a repo it just created in a scratch directory -- no session claim can name it",
    ("coordinator_core", "git/tests/test_git_state_tree_diff_and_trailers.py", "test_diff_matches_git_for_add_modify_delete_rename_mode_and_nested", "Path.rename", "(repo / 'ren_old.txt').rename(repo / 'ren_new.txt')", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/dispatch_emit/ask_stage.py", "_set_aside_prior_report", "Path.replace", "report.replace(prior)", 1): "sets a prior run's row report aside to `<id>.prior.md` under the gitignored `.coordinator-local/` dispatch-reports tree; machine-written, never T-claimed, and both ends are ignored paths outside the safe-commit offer",
    ("coordinator_core", "ops/dispatch_emit/ask_stage.py", "_undo_set_aside", "Path.replace", "prior.replace(report)", 1): "undoes that set-aside when the stage fails before its manifest lands: restores the report to its ORIGINAL ignored path; an undo, not a forward relocation",
    ("coordinator_core", "ops/dispatch_emit/run_token.py", "release", "os.replace", "os.replace(claimed, live)", 1): "run-token record `.claimed` -> live under the run's own machinery directory; a token file is engine bookkeeping, never a session-touched work path",
    ("coordinator_core", "ops/dispatch_emit/terminal_commit_stamp.py", "_undo_archive", "os.replace", "os.replace(move.dst, move.src)", 1): "rollback of an archive move after a failed terminal commit -- restores content to its ORIGINAL path, so a pre-existing claim on src stays correctly attributed; an undo, not a forward relocation (moved here from terminal_commit.py)",
    ("coordinator_core", "ops/dispatch_emit/ask_stage_plan.py", "_set_aside_prior_report", "Path.replace", "report.replace(prior)", 1): "same set-aside as ask_stage.py's entry: a prior row report to `<id>.prior.md` under the gitignored dispatch-reports tree; machine-written, never T-claimed",
    ("coordinator_core", "ops/dispatch_emit/run_token.py", "_adopt_expired_claim", "os.replace", "os.replace(claimed, aside)", 1): "run-token `.claimed` record renamed aside so exactly one adopter wins an expired claim; engine bookkeeping under the run's machinery directory, never a session-touched work path",
    ("coordinator_core", "ops/dispatch_emit/ask_fanout.py", "_fanout", "os.replace", "os.replace(src, dest)", 1): "publishes a freshly staged record from the fanout stage dir into place; dest must not exist (refused otherwise) and src is engine scratch, so there is no claim on either end to carry",
    ("coordinator_core", "git/ref_lock.py", "_claim_owner", "os.replace", "os.replace(owner, claimed)", 1): "ref-lock owner file renamed to claim a dead holder's recovery, so two racing recoverers cannot both reap; .git/ internals, outside claimable space",
    ("coordinator_core", "git/ref_lock.py", "_resolve_lock", "os.replace", "os.replace(lock, gitdir / ref)", 1): "a stale ref lock holding the completed new sha is renamed over its ref, finishing git's own lock-then-rename protocol; .git/ internals, never a claimable working-tree path",
    ("coordinator_core", "git/ref_lock.py", "_resolve_lock", "os.replace", "os.replace(lock, dest)", 1): "a stale ref lock moved aside into the .git/ recovery dir: git bookkeeping, never a claimable working-tree path, so no T-claim exists on either end",
    ("coordinator_core", "git/index_write.py", "_recover_dead_writer", "os.replace", "os.replace(owner, claimed)", 1): "index-lock owner file renamed to claim a dead writer's recovery, so two racing recoverers cannot both reap; .git/ internals, outside claimable space",
    ("coordinator_core", "git/index_write.py", "_reclaim_ownerless_lock", "os.replace", "os.replace(lock_path, dest)", 1): "an ownerless, unheld, aged index.lock moved aside to `index.lock.reclaimed-<ts>-<pid>` in the same .git/ dir: git bookkeeping, never a claimable working-tree path, so no T-claim exists on either end",
    ("coordinator_core", "ops/fleet/terminal_sizing_drain.py", "land_moves", "os.replace", "os.replace(str(m.src), str(m.dst))", 1): "same F-5 archival-mover shape as archive_and_commit's entry: pre-planned moves of already-terminal sizing records, no live touch-claim by construction, no session_id in scope",
    ("coordinator_core", "ops/fleet/terminal_sizing_drain.py", "_revert_moves", "Path.rename", "m.dst.rename(m.src)", 1): "undo of land_moves after a failed batch -- restores content to its ORIGINAL path, same reasoning as archive_and_commit's m.dst.rename(m.src) entry",
    ("coordinator_core", "ops/worker_cleanup.py", "remove_scratch", "os.rename", "os.rename(target, tomb / f'{os.path.basename(target)}-{time.time_ns()}')", 1): "tombstone delete of a worker-owned scratch/codex-tmp or scratch/tmp path, same as scratch_delete.delete_declared's entry: a delete, not a relocation; no T-claim exists on scratch temp",
    ("coordinator_core", "ops/run_paths_trash.py", "trash_declared", "os.rename", "os.rename(target, tomb / f'{target.name}-{time.time_ns()}')", 1): "tombstone delete, same as scratch_delete.delete_declared's entry: a delete, not a relocation; the tombstone holds no session work",
    ("coordinator_core", "ops/dispatch_emit/run_scratch_reap.py", "_tombstone", "os.rename", "os.rename(target, tomb / f'{time.time_ns()}-{seq}-{target.name}')", 1): "tombstone delete, same as scratch_delete.delete_declared's entry: a delete, not a relocation; a reaped path is a ledgered run-scratch dir or a scratch.keep'd tree under scratch/, normalise_rel-confined and git-index-refused when tracked, never a T-claimed work path",
    ("coordinator_core", "warm/tests/test_stall_dump_survives_recycle.py", "test_diagnosis_names_the_record_and_recovers_the_leg_after_release", "Path.rename", "record.rename(named)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/dispatch_emit/tests/test_halt_commit_relay_layout_e2e.py", "test_another_agents_transcript_behind_a_relay_record_is_denied", "Path.rename", "spawn.rename(spawn.with_name('agent-cafe00000001.jsonl'))", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/dispatch_emit/tests/test_spine_read_depends_on_plan.py", "_archive", "Path.rename", "src.rename(dest)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/review_freeze_diff.py", "_shelve_prior_attempt", "Path.rename", "diff_path.rename(diff_path.parent / f'{stem}.attempt{n}.diff')", 1): "shelves an earlier attempt's frozen review diff beside itself under the review-trail machinery directory (gitignored, machine-written); never a T-claimed work path",
    ("coordinator_core", "ops/review_freeze_diff.py", "_shelve_prior_attempt", "Path.rename", "sha_path.rename(sha_path.parent / f'{stem}.attempt{n}.head.sha')", 1): "the frozen diff's head-sha companion, shelved with it; same review-trail machinery reasoning as the diff entry above",
    ("coordinator_core", "ops/tests/test_goal_kr_cascade.py", "test_kr_waits_for_every_citing_plan", "Path.rename", "a.rename(plans / 'a.md')", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/tests/test_plan_seam_check.py", "_archive", "Path.rename", "(root / live).rename(moved)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/tests/test_research_close.py", "test_moving_reported_strays_into_scratch_then_reclosing_records_every_output", "shutil.move", "shutil.move(str(research / n), str(scratch / n))", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "session/scope.py", "unarchive_on_resume", "os.rename", "os.rename(os.path.join(src, name), dst)", 1): "unarchive_on_resume: src is the archived session directory under the .git/ subtree, categorically outside claimable space -- same reasoning as this module's archive() entry",
    ("coordinator_core", "session/scope.py", "unarchive_on_resume", "os.rename", "os.rename(src, live)", 1): "unarchive_on_resume: archived session directory back to its live slot, both under the .git/ subtree -- same reasoning as the entry above",
    ("coordinator_core", "session/tests/test_touch_record_last_seen_hashes.py", "_rotate", "os.replace", "os.replace(live, dest)", 1): "test helper reproducing touch_record's own sink rotation on a tmp_path sink -- the sink is the session engine's bookkeeping substrate, same as touch_record._rotate_oversized's entry",
    ("coordinator_core", "testing/suite_run_record.py", "_demote_current", "os.replace", "os.replace(staged, prev)", 1): "suite-run record two-slot demotion (current -> previous) under the machinery record directory; engine-written test telemetry, never a T-claimed work path",
    ("coordinator_core", "testing/suite_run_record.py", "_demote_current", "os.replace", "os.replace(staged, prev)", 2): "second leg of the same two-slot demotion; byte-identical call, identical reasoning",
    ("coordinator_core", "testing/suite_run_record.py", "write_run", "os.replace", "os.replace(log_path, tmp_log)", 1): "moves the run's captured log into the record directory's own staging name; engine-written test telemetry, never a T-claimed work path",
    ("coordinator_core", "testing/suite_run_record.py", "write_run", "os.replace", "os.replace(staged, rec / f'current.{ext}')", 1): "atomic staged -> current publish of the run record; temp source never claimed",
    ("coordinator_core", "warm/door/tests/test_door_resolves_published_engine_pointer.py", "test_posix_door_resolves_pointer_and_refuses_with_rungs", "Path.rename", "(stub / 'coordinator_core' / '_engine_stamp').rename(tmp_path / 'stamp.held')", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "warm/tests/test_election_posix.py", "test_socket_identity_and_ownership_checked_unlink", "os.replace", "os.replace(successor, path)", 1): "test fixture: swaps a socket file under tmp_path to simulate a successor owner -- a socket is not a claimable work path",
    ("coordinator_core", "warm/tests/test_server_posix.py", "test_ctx_shutdown_removes_only_its_own_socket_file", "os.replace", "os.replace(successor, endpoint)", 1): "test fixture: swaps a socket file under tmp_path to simulate a successor owner -- a socket is not a claimable work path",
    ("coordinator_core", "workweek_start/header.py", "reset_week", "shutil.move", "shutil.move(str(f), str(dest / f.name))", 1): "reset_week archives the closed-out week's daily/priority files into the week archive -- finished artifacts of a week being closed, not files an agent is editing this session; the reset is a bulk ceremony with no session id in scope to restate a claim onto",
    ("coordinator_core", "workweek_start/header.py", "reset_week", "shutil.move", "shutil.move(str(f), str(root / ARCHIVE_DIR / header_week.isoformat() / f.name))", 1): "reset_week archives the closed-out week's HEADER.priorities.* fragments -- finished artifacts of a week being closed, not files an agent is editing this session; same bulk ceremony as the daily-file move above, no session id in scope",
    ("bin", "block-discharge.py", "cmd_archive", "os.replace", "os.replace(source, dest)", 1): "archives a finished per-session ledger under the ledger store (outside the worktree) -- not a work path any session T-claims",
    ("coordinator_core", "ops/dispatch_emit/landing_export.py", "build_landing_export", "os.replace", "os.replace(base, out)", 1): "renames a scratch run_base export dir into the scratch out_dir (guarded to live under scratch/) -- scratch export tree, never a claimable work path",
    ("coordinator_core", "ops/research_reground.py", "_reground_sync", "os.replace", "os.replace(report, scratch / stale_name)", 1): "moves the stale research report into the run's own scratch dir as the stale copy -- a generated scratch artifact, not a file an agent is editing under a T-claim",
    ("coordinator_core", "ops/dispatch_emit/tests/test_requirements_ledger_archived_sizing.py", "test_archived_only_sizing_resolves_and_read_ledger_returns_rows", "Path.replace", "(repo / REL).replace(archived)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/dispatch_emit/tests/test_requirements_ledger_archived_sizing.py", "test_ledger_gate_over_an_archived_sizing_is_not_unreadable", "Path.replace", "(repo / REL).replace(archived)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/dispatch_emit/tests/test_requirements_ledger_archived_sizing.py", "test_mutate_register_on_archived_sizing_writes_the_archive_only", "Path.replace", "(repo / REL).replace(archived)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/_app_session_build_guard.py", "acquire_tree_lock", "os.rename", "os.rename(path, aside)", 1): "sets a dead holder's validate-lock file aside to a unique `.stale-<pid>-<rand>` sibling and unlinks it, so exactly one reclaimer wins; engine lock bookkeeping under the handle dir, never a T-claimed work path",
    ("coordinator_core", "ops/fleet/memo_sent_records.py", "migrate_legacy_ledgers", "os.replace", "os.replace(src, dst)", 1): "retires the legacy sent-memo ledgers into `retired-ledgers/` under the machinery outbox directory (gitignored, machine-written); never a session-touched work path, and a one-shot idempotent migration with no session id in scope",
    ("coordinator_core", "ops/ceremony/tests/test_close_background.py", "_cascade_repo", "Path.rename", "path.rename(dest)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/dispatch_emit/tests/test_halted_record_fires_cascade.py", "_seed_baton", "Path.rename", "path.rename(dest)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/dispatch_emit/tests/test_land_run_reclose.py", "test_a_digest_run_id_without_the_workflow_suffix_matches_the_record_key", "shutil.move", "shutil.move(env.record_file, env.repo / run_close.close_job_path(f'{KEY}.workflow'))", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/dispatch_emit/tests/test_run_baton_cascade.py", "_baton", "Path.rename", "path.rename(dest)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "ops/dispatch_emit/ask_fanout.py", "_fanout", "os.replace", "os.replace(src, dest)", 2): "the non-waiters publish of a freshly staged record from the fanout stage dir into place, after the already-exists refusal; src is engine scratch and dest is a gitignored machinery path, so no claim exists on either end -- same reasoning as the waiters-branch entry (#1)",
    ("coordinator_core", "agent_pipe/bridge.py", "_claim_inbox", "os.replace", "os.replace(path, claimed)", 1): "atomic claim-rename of the agent-pipe inbox file to a unique `.claimed.<pid>.<rand>` sibling, read then unlinked, so exactly one drainer takes each line; machinery state outside any T-claimable work path",
    ("coordinator_core", "agent_pipe/mailbox.py", "drain", "os.replace", "os.replace(path, consumed)", 1): "atomic claim-rename of a session mailbox file to a unique consumed name, read then unlinked; ephemeral machinery bookkeeping, never a T-claimed work path",
    ("coordinator_core", "benchmarks/land_swap_hook_window.py", "_poison_tree", "os.replace", "os.replace(staged, path)", 1): "benchmark swaps a `.swap` staged sibling over a module inside an engine-root copy the benchmark owns, to simulate a tree replaced mid-run; atomic tmp->final publish, never the live worktree or a claimable work path",
    ("coordinator_core", "benchmarks/land_swap_hook_window.py", "_replace_retrying", "os.replace", "os.replace(staged, target)", 1): "same benchmark-owned engine-root copy as `_poison_tree`: atomic `.swap` tmp->final replacement (module and engine-stamp file) retried on a reader-held PermissionError; temp source never claimed",
    ("coordinator_core", "benchmarks/land_swap_hook_window.py", "_write_marks", "os.replace", "os.replace(staged, path)", 1): "publish-round arm writes its phase-marks JSON to a benchmark-owned tmp runtime path by atomic `.tmp` tmp->final replace; temp source never claimed",
    ("coordinator_core", "group_em/gem_home_prune.py", "_archive_batons", "shutil.move", "shutil.move(str(src), str(dst))", 1): "archives consumed group-EM baton files under the machine-local group-em home (`<settings-home>/group-em`), which is never inside a checkout (gem_home.inside_checkout refuses it), so no session T-claims a path under it",
    ("coordinator_core", "testing/baseline_cache.py", "_evict_one", "os.rename", "os.rename(aside, entry)", 1): "restores the evicting entry to its original name under scratch/baseline-cache/ when a lease appeared -- an undo to the ORIGINAL path inside gitignored scratch machinery, not a forward relocation",
    ("bin", "unimatrix-rekey.py", "main", "os.replace", "os.replace(os.path.join(os.path.expanduser(SESS), k), os.path.join(os.path.expanduser(SESS), want))", 1): "re-keys a session registry file inside the unimatrix session store (outside the worktree); engine registry state, never a T-claimed work path",
    ("coordinator_core", "ask_spool/record.py", "claim", "os.rename", "os.rename(src, dst)", 1): "engine ask-spool bookkeeping: an atomic rename between the spool's own pending/claimed/reading names so exactly one drainer wins; spool state, never a T-claimed work path",
    ("coordinator_core", "ask_spool/record.py", "mark_minted", "os.rename", "os.rename(entry_path(repo_root, spool_id, CLAIMED_SUFFIX), dst)", 1): "engine ask-spool bookkeeping: an atomic rename between the spool's own pending/claimed/reading names so exactly one drainer wins; spool state, never a T-claimed work path",
    ("coordinator_core", "ask_spool/record.py", "release", "os.rename", "os.rename(claimed, entry_path(repo_root, spool_id))", 1): "engine ask-spool bookkeeping: an atomic rename between the spool's own pending/claimed/reading names so exactly one drainer wins; spool state, never a T-claimed work path",
    ("coordinator_core", "ask_spool/record.py", "withdraw", "os.rename", "os.rename(src, dst)", 1): "engine ask-spool bookkeeping: retires a spool entry to its <id>.withdrawn terminal name; spool state, never a T-claimed work path",
    ("coordinator_core", "ask_spool/record.py", "_reclaim_stale_claimed", "os.rename", "os.rename(claimed, aside)", 1): "engine ask-spool bookkeeping: renames a stale .claimed spool entry aside so exactly one drainer reclaims it; spool state, never a T-claimed work path",
    ("bin", "tests/test_archive_stamp_cli_resolve_memo_batch.py", "_move", "Path.replace", "Path(src).replace(dst)", 1): "test stand-in for relocate_touched_path (monkeypatched over it): replaces a pytest tmp_path inbox memo into tmp_path -- not the process's real worktree, outside any session's claimable space",
    ("coordinator_core", "ops/dispatch_emit/tests/test_grind_lessons_undeclared_fix_lands.py", "run", "Path.rename", "(profiles / 'bug.yaml').rename(profiles / f'{PROFILE}.yaml')", 1): "test fixture: renames a tmp_path-scoped profile yaml it created, outside any session's claimable space",
    ("coordinator_core", "group_em/box_transport.py", "_reclaim", "os.rename", "os.rename(path, aside)", 1): "renames a stale box-transport lock file aside so exactly one caller reclaims it; machine-local group-em lock state, never a T-claimed work path",
    ("coordinator_core", "remote_engine/background.py", "run_child", "os.replace", "os.replace(_params_path(key), claim)", 1): "claims a queued remote-engine params file by renaming it to a .claimed sibling so exactly one child runs it; queue state, never a T-claimed work path",

    # --- 2026-11-15: sites that landed 2026-11-13..15 without an entry. Each read at its own call site. ---
    ("coordinator_core", "benchmarks/live_root_swap_spike.py", "_swap_scenario", "os.rename", "os.rename(old, new)", 1): "benchmark rotates the package dir inside a throwaway root the spike builds under gitignored `scratch/live-root-swap-spike/` to time a live-root swap; never the live worktree's tracked paths or a claimable work path (35e1943787)",
    ("coordinator_core", "gem_inbox_apply.py", "apply_manifest", "os.replace", "os.replace(src, dst)", 1): "applies the manifest's `moves`: closed-out inbox memos relocated to their archive homes by a one-shot CLI with no session_id in scope; the paths are listed in the manifest's one scoped commit pathspec, and the run's own writes are declared via declare_write -- same closed-out-artifact reasoning as ops/fleet/memo_reconcile_outbox (5e480be2fc)",
    ("coordinator_core", "learn_lessons_pipeline/mechanical_close.py", "apply_verdicts", "Path.replace", "src.replace(dest)", 1): "archives a just-closed lessons row to archive/lessons/<YYYY-MM>/ inside the in-process mechanical close with no session_id in scope; the caller (apply.mechanical_close) declare_writes every archived_from and archived path right after, so both ends reach the session's scope (e347059d86)",
    ("coordinator_core", "ops/dispatch_emit/land_resume.py", "_finish_claimed", "os.replace", "os.replace(claimed, claimed.with_name(run_id + DONE_SUFFIX))", 1): "resumable-landing queue state transition `.claimed` -> `.done` under the warm runtime dir of the engine clone, never inside a repo; engine queue bookkeeping, never a T-claimed work path (bdfcd1821b)",
    ("coordinator_core", "ops/dispatch_emit/land_resume.py", "_finish_claimed", "os.replace", "os.replace(claimed, claimed.with_name(run_id + PENDING_SUFFIX))", 1): "resumable-landing queue state transition `.claimed` -> pending (requeue) under the warm runtime dir; engine queue bookkeeping, never a T-claimed work path (bdfcd1821b)",
    ("coordinator_core", "ops/dispatch_emit/land_resume.py", "_reclaim_stale", "os.rename", "os.rename(path, directory / (run_id + PENDING_SUFFIX))", 1): "returns a dead claimer's `.claimed` queue entry to pending under the warm runtime dir; engine queue bookkeeping, never a T-claimed work path (bdfcd1821b)",
    ("coordinator_core", "ops/dispatch_emit/land_resume.py", "next_due", "os.rename", "os.rename(src, dst)", 1): "atomic pending -> `.claimed` rename so exactly one drainer takes a due entry, under the warm runtime dir; engine queue bookkeeping, never a T-claimed work path (bdfcd1821b)",
    ("coordinator_core", "ops/dispatch_emit/land_resume.py", "next_due", "os.rename", "os.rename(src, dst)", 2): "the byte-identical claim rename of the not-expired branch; same pending -> `.claimed` queue bookkeeping as #1 (bdfcd1821b)",
    ("coordinator_core", "ops/dispatch_emit/tests/test_ask_stage_sizing_plan_edge_stages_plan.py", "_move_plan", "Path.rename", "src.rename(repo / dest)", 1): "test fixture: moves a plan inside a pytest tmp_path repo, outside any session's claimable space (4255043a09)",
    ("coordinator_core", "ops/dispatch_emit/tree_write_fence.py", "record_refusal", "os.replace", "os.replace(path, path.with_name(REFUSALS_FILE + '.corrupt'))", 1): "sets an unparseable tree-write-refusals.json aside to `.corrupt` inside the run's own record dir; engine run-record bookkeeping, not a session-touched work path, and the live file is re-written and declare_written right after (54887c3317)",
    ("coordinator_core", "ops/tests/test_plan_prep_gate.py", "_move_to_month_folder", "Path.rename", "src.rename(dest)", 1): _TMP_FIXTURE_REASON,
    ("coordinator_core", "percolate/tests/test_source_preflight.py", "bare_mirror", "Path.rename", "_copy_repo(_repo_trio, 'mirror-unstamped', tmp_path).rename(tmp_path / 'mirror')", 1): "test fixture: renames a repo copy it created under pytest tmp_path, outside any session's claimable space (22b1f00a3d)",
    ("coordinator_core", "session/claim_index.py", "_begin_index", "os.replace", "os.replace(index_dir, f'{index_dir}{_RETIRED_MARK}{token}')", 1): "retires the claim-index directory aside to a unique `.retired-<token>` sibling before a rebuild, then sweeps it; the session engine's own derived index under its state dir, never a T-claimed work path (bb53e37907)",

    # --- 2026-12-01: sites that landed without an entry, each read at its call site; stale entries removed. ---
    ('bin', '_unimatrix/adapters/muse.py', '_move_custody', 'os.replace', "os.replace(_custody_dir() / f'{msg_id}.{old}', _custody_dir() / f'{msg_id}.{new}')", 1): "advances a muse custody record between lifecycle suffixes (`<msg>.<old>` to `<msg>.<new>`) inside `muse-legs/custody` under the settings-home `unimatrix` state dir; machine-local engine state outside every worktree, never a T-claimable work path",
    ('coordinator_core', 'ops/deletion_log.py', '_rotate', 'os.rename', 'os.rename(path, rotated)', 1): "rotates the gitignored deletion log (.coordinator-local or settings-home logs) to a uniquely named sibling; engine telemetry, never a claimable work path",
    ('bin', '_unimatrix/adapters/muse.py', '_preserve', 'Path.rename', 'queue.rename(destination)', 1): "moves a corrupt or retired muse queue file to a uuid-named file in the sibling `custody` evidence dir of the settings-home `unimatrix/muse-legs` state; machine-local, outside every worktree, never a T-claimable work path",
    ('bin', '_unimatrix/adapters/muse.py', '_replace_bytes', 'os.replace', 'os.replace(name, path)', 1): "publishes a NamedTemporaryFile this function created beside `path` (muse-legs state under settings-home) over its final name; the temp source did not exist before the call, so no claim can name it",
    ('bin', '_unimatrix/adapters/vibe.py', '_evict_stale_marker', 'os.rename', 'os.rename(marker, aside)', 1): "sets a stale `<sid>.wake.json` wake marker aside to a unique `.stale` sibling in the vibe spool state, then unlinks it (or links a rival waker's fresh claim back); a delete/undo of machine-local state under settings-home, not a relocation of session work",
    ('bin', 'publish.py', '_claim_tree', 'os.replace', 'os.replace(src, dest)', 1): "claims a stored per-sha publish-export tree by one directory rename inside the export base under `paths.scratch_root` (machine-local, gitignored); the tree is a git export materialised by publish itself, so no session holds a claim, nested or otherwise, under it",
    ('bin', 'tests/test_headless_em_launch.py', 'test_resume_mint_uses_existing_authority_and_exact_fire', 'Path.rename', 'script.rename(outside)', 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_publish_diff_driven_parity.py', '_rename', 'Path.rename', "(root / 'old_name.txt').rename(root / 'new_name.txt')", 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_doctrine_seed.py', 'test_conflicting_skill_can_be_retried_without_deleting_foreign_content', 'Path.rename', "(dest / 'alpha').rename(dest / 'operator-alpha')", 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_install.py', 'test_runtime_skill_failure_withholds_ready_and_allows_retry', 'Path.rename', "(dest / 'one').rename(dest / 'operator-one')", 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_peer_router.py', 'go', 'Path.replace', 'replaced.replace(path)', 1): "test fixture: swaps a roster entry file inside the `box` fixture's private tempfile.mkdtemp directory (short-path for the AF_UNIX limit, not pytest tmp_path), outside any session's claimable space",
    ('bin', 'tests/test_unimatrix_shared_mirror_retirement.py', 'run', 'Path.rename', 'key.rename(new_key)', 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_shared_mirror_retirement.py', 'run', 'Path.rename', 'path.rename(new_path)', 1): _TMP_FIXTURE_REASON,
    ('bin', 'unimatrix-agy-doorbell.py', 'claim_next', 'os.replace', 'os.replace(ddir / name, rung)', 1): "claims the oldest `<id>.msg` doorbell file by renaming it to `<id>.rung` inside the agy-legs doorbell dir under settings-home `unimatrix/`; machine-local spool, never a T-claimable work path",
    ('bin', 'unimatrix-agy-hook-pretool.py', 'claim_spool', 'os.replace', 'os.replace(old, mine)', 1): "re-claims a stale `<conv>.queue.claimed.*.jsonl` left by a crashed hook under a fresh unique claim name in `state_dir()` (settings-home `unimatrix/agy-legs`); machine-local spool, never a T-claimable work path",
    ('bin', 'unimatrix-agy-hook-pretool.py', 'claim_spool', 'os.replace', 'os.replace(spool, mine)', 1): "Windows branch: claims the leg's `<conv>.queue.jsonl` spool under the nt spool lock by renaming it to a unique `.queue.claimed.<ns>-<pid>.jsonl`, then recreates an empty spool; machine-local spool in settings-home `unimatrix/agy-legs`, never a T-claimable work path",
    ('bin', 'unimatrix-agy-hook-pretool.py', 'claim_spool', 'os.replace', 'os.replace(spool, mine)', 2): "POSIX branch: claims the leg's `<conv>.queue.jsonl` spool under an flock by renaming it to a unique `.queue.claimed.<ns>-<pid>.jsonl`, then recreates an empty spool; machine-local spool in settings-home `unimatrix/agy-legs`, never a T-claimable work path",
    ('coordinator_core', 'agent_pipe/agy.py', 'take_spool', 'os.replace', 'os.replace(path, claimed)', 1): "claims `<conversation>.queue.jsonl` under its sidecar lock by renaming it to a pid-and-uuid `.claim.` name, reads it, then unlinks it; the spool lives in `spool_dir()` (settings-home `unimatrix/agy-legs`), machine-local, never a T-claimable work path",
    ('coordinator_core', 'ask_spool/drain.py', '_unmint', 'os.rename', 'os.rename(path, record.entry_path(root, sid))', 1): "returns a minted ask-spool entry that never fired to its pending name; the entry lives in `<repo>/.coordinator-local/ask-spool/`, which `.gitignore` excludes (`.coordinator-local/*`), engine spool state that no session writes or T-claims",
    ('coordinator_core', 'bash_guards/tests/test_git_tree_facts_spawns.py', 'test_staged_file_replaced_by_dir_and_back', 'Path.rename', "(root / 'd').rename(root / 'd_old')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'codex_runner/codex_spawn_env.py', 'writeback_codex_auth', 'os.replace', 'os.replace(part, dst)', 1): "publishes `auth.json.<pid>.<uuid>.part`, which this function copied into the real codex home, over that home's `auth.json`; the temp source did not exist before the call, and the codex home is per-user machine state outside every worktree",
    ('coordinator_core', 'git/store_hygiene.py', '_lock_unheld', 'os.rename', 'os.rename(path, probe)', 1): "Windows-only probe (returns early off nt): renames a git store `.lock` file (a midx or pack lock under `.git`) to a `.probe` sibling to test whether a process holds it open; git-internal lock state, never a tracked or T-claimable work path",
    ('coordinator_core', 'git/store_hygiene.py', '_lock_unheld', 'os.rename', 'os.rename(probe, path)', 1): "restores the git store `.lock` file the probe above renamed to its original path; an undo of that probe, not a relocation of session work",
    ('coordinator_core', 'install/pruner_runner.py', 'run_once', 'Path.replace', "path.replace(path.with_name(path.name + '.1'))", 1): 'rotates the machine-local pruner log (`pruner_log_path()`) to its `.1` sibling when it exceeds MAX_LOG_BYTES; a log rotation of installer state, not a claimable work path',
    ('coordinator_core', 'install/host_install_grok.py', '_build_managed', 'os.rename', 'os.rename(managed, old)', 1): "sets the previous generated Grok plugin copy aside under the settings home before the new one takes its path; installer state outside every worktree, not a T-claimable work path",
    ('coordinator_core', 'install/host_install_grok.py', '_build_managed', 'os.rename', 'os.rename(new, managed)', 1): "publishes a fully built Grok plugin copy from its sibling staging folder under the settings home; installer state outside every worktree, not a T-claimable work path",
    ('coordinator_core', 'install/host_install_grok.py', '_build_managed', 'os.rename', 'os.rename(old, managed)', 1): "puts the previous Grok plugin copy back when the publish rename fails; installer state outside every worktree, not a T-claimable work path",
    ('coordinator_core', 'install/settings_home_cutover.py', '_rename', 'os.rename', 'os.rename(ctx.old, ctx.new)', 1): "the settings-home cutover's one rename of the legacy per-user settings directory (`ctx.old`) to its new name (`ctx.new`), both under the user's home `ctx.base`; machine-local settings state outside every worktree, journaled for undo, not a T-claimable work path",
    ('coordinator_core', 'install/settings_home_cutover.py', 'undo', 'os.rename', 'os.rename(ctx.new, ctx.old)', 1): "undo of the cutover rename above: returns the per-user settings directory (`ctx.new`) to its legacy name under the user's home; machine-local settings state outside every worktree, not a T-claimable work path",
    ('coordinator_core', 'install/settings_home_cutover.py', 'undo', 'os.rename', 'os.rename(ctx.old, dest)', 1): "undo of the cutover: sets a recreated legacy settings directory aside into the cutover journal's `setaside/` dir before the rename back; machine-local settings state under the user's home, an aside, not a relocation of session work",
    ('coordinator_core', 'install/test_check_install_singularity.py', 'test_doe_authoring_tree_with_marketplace_fallback', 'shutil.move', "move(home['flat_path'], cache)", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'install/tests/test_host_install_grok.py', 'test_moved_source_leaves_one_registration_and_keeps_personal_files', 'shutil.move', 'shutil.move(str(old), str(new))', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'install/tests/test_settings_home_cutover.py', 'test_apply_after_a_bare_move_rewrites_holders_without_renaming', 'os.rename', 'os.rename(ctx.old, ctx.new)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/dispatch_emit/run_scratch_reap.py', '_tombstone_external', 'os.rename', 'os.rename(target, beside)', 1): "fallback when the tombstone dir is on another volume: renames a run-scratch directory that lives OUTSIDE the repo (the system temp root, owner-marked, kept dirs skipped) to a `.deleted-` sibling beside itself for the temp-root age prune; a delete of machine-local temp state, never a T-claimable work path",
    ('coordinator_core', 'ops/dispatch_emit/run_scratch_reap.py', '_tombstone_external', 'os.rename', 'os.rename(target, tomb / stem)', 1): "tombstones a run-scratch directory that lives OUTSIDE the repo (the system temp root, owner-marked, kept dirs skipped) into the repo's gitignored `scratch/` tombstone dir; a delete of machine-local temp state, never a T-claimable work path",
    ('coordinator_core', 'ops/dispatch_emit/tests/test_ask_stage.py', 'test_static_brief_git_command_locates_workspace_from_other_cwd', 'Path.rename', "(repo / 'docs').rename(workspace / 'docs')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/dispatch_emit/tests/test_ask_stage_kept_review_hunks.py', 'test_refire_refuses_unaccounted_owned_plan_drift', 'Path.rename', "audit.rename(other / 'notes.jsonl')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/dispatch_emit/tests/test_export_closure_cold_budget.py', 'test_cache_is_keyed_by_blob_not_by_process_or_worktree_path', 'Path.rename', 'repo.rename(moved)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/dispatch_emit/tests/test_grind_bookkeep.py', 'close', 'Path.replace', 'src.replace(dest)', 1): "test fixture: stub close op archives a row file inside its tmp_path repo -- outside any session's claimable space",
    ('coordinator_core', 'ops/dispatch_emit/tests/test_stage_wait_status.py', '_mint', 'os.rename', 'os.rename(path, record.entry_path(str(repo), spool_id, record.CLAIMED_SUFFIX))', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/fleet/pytest_basetemp_sweep.py', 'tombstone_one', 'os.replace', 'os.replace(path, dest)', 1): "tombstones a dead pytest basetemp directory into its parent's `.reap` dir for a later reap; pytest temp-root state outside every worktree, a delete, not a relocation of session work",
    ('coordinator_core', 'ops/tests/test_prune_claude_temp_live_and_budget.py', 'test_roots_due_only_for_a_dead_unmarked_run_or_a_nonempty_reap', 'Path.rename', 'd.rename(target)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/workflow_fire/headless.py', '_run_pinned_test_leg', 'os.replace', 'os.replace(pending, baseline_output)', 1): "publishes `<baseline_output>.<uuid>.tmp`, a copy this function just made of the test leg's baseline export, over `baseline_output` (a run-artifact path); the temp source did not exist before the call, so no claim can name it",
    ('coordinator_core', 'ops/workflow_fire/tests/test_headless_idempotent.py', 'test_refire_issued_ask_keeps_run_id_in_fire_record', 'Path.rename', 'original.rename(script)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'percolate/shadow_store.py', '_discard', 'os.replace', 'os.replace(entry, self._doomed_name(entry.name))', 1): "renames a shadow-store entry out of lookup's reach before `reap_doomed` deletes it; the store root is `coordinator_temp_root(toplevel)/publish-shadow-store` (machine-local temp state outside the worktree), a delete, not a relocation of session work",
    ('coordinator_core', 'project_doctrine.py', 'migrate', 'os.replace', 'os.replace(cp, ap)', 1): "one-shot `CLAUDE.md` to `AGENTS.md` rename at a doctrine root, taken only when AGENTS.md is absent. Three callers: `group_em/gem_home.py` (the machine-local group-em home, no worktree), and `ops/repo_setup.py::_step_render_docs` and `ops/repo_induct/_doctrine_fill.py::_fill_agents_md`, both on a project repo root where CLAUDE.md is a tracked file a session CAN have T-claimed. Not routed through `relocate_touched_path` because `migrate` runs inside those ops with no session id; it re-declares both halves of the rename through the DR-276 seam (`declare_write(ap)` then `declare_write(cp)`, pinned by `test_project_doctrine.py::test_changes_declare_both_paths_and_noops_declare_nothing`), so the new name is claimed and the old name's deletion is recorded by the migrating session and no claim is stranded",
    ('coordinator_core', 'temp_layout.py', 'retain_latest', 'os.replace', 'os.replace(src, dest)', 1): "moves all but the newest `keep` pytest run directories under `root` into `<root>/.reap/` (selected by `parse_pytest_run_dir`, symlinks skipped); pytest temp-root state outside every worktree, a delete in waiting, not a relocation of session work",
    ('coordinator_core', 'testing/baseline_cache.py', '_replace_retry', 'os.replace', 'os.replace(src, dst)', 1): "retrying directory rename for the baseline cache under `<toplevel>/scratch/baseline-cache/<sha40>` (partial-to-entry publish at the `partial` call, evict-aside at the `aside` call); `scratch/` is gitignored and the entries are baseline exports the cache built itself, so no session claim can sit under them",
    ('coordinator_core', 'tests/test_settings_home.py', 'test_re_resolves_after_the_move_without_a_memo', 'Path.rename', '(base / LEGACY_SETTINGS_DIR_NAME).rename(base / SETTINGS_DIR_NAME)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'warm/server.py', '_darwin_non_bundle_executable', 'os.replace', 'os.replace(staged, target)', 1): "publishes `python-worker.<pid>.tmp`, a copy of the framework Mach-O this function just staged beside the target in the warm engine's `dest_dir`, over `<dest_dir>/python-worker`; the temp source did not exist before the call and the dir is machine-local engine state",
    ('coordinator_core', 'warm/server.py', '_retain_worker_crash', 'os.replace', 'os.replace(log, target)', 1): "retains a dead worker's stderr log as `<stall_dir>/worker-crashes/<pid>-<utc>.log` (copy-and-unlink fallback), trimmed to WORKER_CRASH_KEEP; warm-engine stall-dump state, not a claimable work path",
    ('coordinator_core', 'hooks/submit_bug_blitz.py', '__enter__', 'os.rename', 'os.rename(self._path, grave)', 1): "renames a stale per-session submit lock file under the scratch root aside to a grave name before retaking the lock; a lock file is engine scratch no session T-claims",
    ('coordinator_core', 'ops/dispatch_emit/tests/test_grind_compose.py', 'close', 'Path.replace', 'src.replace(dest)', 1): "test fixture: stub close op archives a row file inside its tmp_path repo -- outside any session's claimable space",
    ('coordinator_core', 'warm/tests/test_supervisor_lifecycle_exits.py', 'test_a_supervisor_exits_when_its_root_is_removed_or_renamed_away', 'Path.rename', "root.rename(tmp_path / 'clone.evicting-1')", 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_enroll_source.py', 'test_agents_md_only_doe_layout_resolves', 'Path.rename', "(base / 'global-doctrine' / 'CLAUDE.md').rename(base / 'global-doctrine' / 'AGENTS.md')", 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_reproject_manifest.py', 'test_lock_replaced_with_different_identity_left_byte_identical_seam', 'os.replace', 'os.replace(other, lock)', 1): _TMP_FIXTURE_REASON,
    ('bin', 'unimatrix-doctrine-seed.py', '_recover_skill_stage', 'os.replace', 'os.replace(previous, target)', 1): 'doctrine-seed skill-entry swap (stage, previous, prepared, marker names) under the machine-local agent skills dir it owns, with crash recovery; installed machine state outside the worktree, not a T-claimable work path',
    ('bin', 'unimatrix-doctrine-seed.py', '_recover_skill_stage', 'os.replace', 'os.replace(target, prepared)', 1): 'doctrine-seed skill-entry swap (stage, previous, prepared, marker names) under the machine-local agent skills dir it owns, with crash recovery; installed machine state outside the worktree, not a T-claimable work path',
    ('bin', 'unimatrix-doctrine-seed.py', '_replace_skill_entry', 'os.replace', 'os.replace(prepared, target)', 1): 'doctrine-seed skill-entry swap (stage, previous, prepared, marker names) under the machine-local agent skills dir it owns, with crash recovery; installed machine state outside the worktree, not a T-claimable work path',
    ('bin', 'unimatrix-doctrine-seed.py', '_replace_skill_entry', 'os.replace', 'os.replace(staged_marker, marker)', 1): 'doctrine-seed skill-entry swap (stage, previous, prepared, marker names) under the machine-local agent skills dir it owns, with crash recovery; installed machine state outside the worktree, not a T-claimable work path',
    ('bin', 'unimatrix-doctrine-seed.py', '_replace_skill_entry', 'os.replace', 'os.replace(target, previous)', 1): 'doctrine-seed skill-entry swap (stage, previous, prepared, marker names) under the machine-local agent skills dir it owns, with crash recovery; installed machine state outside the worktree, not a T-claimable work path',
    ('bin', 'unimatrix-vibe-hook-sessionstart.py', 'start_companion', 'os.replace', 'os.replace(staged, marker)', 1): 'atomic staged -> final publish of the companion marker file in machine-local session state; temp source never claimed, outside any T-claimable work path',
    ('coordinator_core', '_settings_home.py', 'migrate_legacy_settings_home', 'os.rename', 'os.rename(legacy, new)', 1): "one-shot rename of the legacy per-user settings directory to its new name (or to a retired sibling) under the user's home; machine-local settings state outside every worktree, not a T-claimable work path",
    ('coordinator_core', '_settings_home.py', 'migrate_legacy_settings_home', 'os.rename', 'os.rename(legacy, retired)', 1): "one-shot rename of the legacy per-user settings directory to its new name (or to a retired sibling) under the user's home; machine-local settings state outside every worktree, not a T-claimable work path",
    ('coordinator_core', 'ask_spool/notice.py', '_consume_follow_notices', 'os.replace', 'os.replace(path, delivered / path.name)', 1): "engine ask-spool bookkeeping: an atomic rename between the spool's own pending/claimed/reading names so exactly one drainer wins; spool state, never a T-claimed work path",
    ('coordinator_core', 'ask_spool/notice.py', '_consume_jsonl', 'os.rename', 'os.rename(path, reading)', 1): "engine ask-spool bookkeeping: an atomic rename between the spool's own pending/claimed/reading names so exactly one drainer wins; spool state, never a T-claimed work path",
    ('coordinator_core', 'ask_spool/tests/test_drain.py', '_refire_of_a_driven_run', 'Path.rename', '(root / RECORD_DIR_ROOT / FIXTURE_RUN).rename(root / RECORD_DIR_ROOT / RUN)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'backlog_grind_assemble/grind_settle_run.py', '_rearchive', 'os.replace', 'os.replace(src, dest)', 1): "archives a landed grind row from its queue source to its archive destination (the move `grind-row close` makes); declares the source before the move and the destination after it (_declare_before_unlink / _declare_under_repo_root), so both ends reach the session's scope",
    ('coordinator_core', 'backlog_grind_assemble/tests/test_settle_run_after_failed_terminal_commit.py', '_stale_run', 'Path.rename', "(root / QUEUE / f'{ROW}.yaml').rename(_archive_target(root))", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'codex_runner/codex_spawn_env.py', '_expose_shared', 'os.replace', 'os.replace(stage, skills / name)', 1): 'atomic stage -> final publish into the isolated per-spawn codex home or its shared skills projection, under the skill refresh lock; machine-local spawn state outside any T-claimable work path',
    ('coordinator_core', 'codex_runner/codex_spawn_env.py', '_seed_home', 'os.replace', 'os.replace(part, dst)', 1): 'atomic stage -> final publish into the isolated per-spawn codex home or its shared skills projection, under the skill refresh lock; machine-local spawn state outside any T-claimable work path',
    ('coordinator_core', 'codex_runner/tests/test_usage_index.py', 'test_same_size_edit_rebuilds_even_with_restored_mtime', 'Path.replace', 'destination.replace(path)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'hooks/tests/test_block_unenumerated_agent_type.py', 'test_a_hash_versioned_cache_is_not_displaced_by_a_newer_source', 'Path.rename', 'cache.parent.parent.rename(hashed)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'install/door_install.py', '_rename_aside', 'os.replace', 'os.replace(displaced, path)', 1): 'installer displaces an installed door/forwarder image it owns under the install root aside, and restores it on rollback; installed machine state outside the worktree, not a T-claimable work path',
    ('coordinator_core', 'install/door_install.py', '_rename_aside', 'os.replace', 'os.replace(path, displaced)', 1): 'installer displaces an installed door/forwarder image it owns under the install root aside, and restores it on rollback; installed machine state outside the worktree, not a T-claimable work path',
    ('coordinator_core', 'install/door_install_manifest.py', '_aside', 'os.replace', 'os.replace(path, displaced)', 1): 'installer places, sets aside and restores door images it owns under the install root, journaled for undo; installed machine state outside the worktree, not a T-claimable work path',
    ('coordinator_core', 'install/door_install_manifest.py', '_place', 'os.replace', 'os.replace(aside, dest)', 1): 'installer places, sets aside and restores door images it owns under the install root, journaled for undo; installed machine state outside the worktree, not a T-claimable work path',
    ('coordinator_core', 'install/door_install_manifest.py', '_place', 'os.replace', 'os.replace(tmp, dest)', 1): 'installer places, sets aside and restores door images it owns under the install root, journaled for undo; installed machine state outside the worktree, not a T-claimable work path',
    ('coordinator_core', 'install/door_install_manifest.py', '_place', 'os.replace', 'os.replace(tmp, dest)', 2): 'installer places, sets aside and restores door images it owns under the install root, journaled for undo; installed machine state outside the worktree, not a T-claimable work path',
    ('coordinator_core', 'install/door_install_manifest.py', 'restore', 'os.replace', 'os.replace(stale, target)', 1): 'installer places, sets aside and restores door images it owns under the install root, journaled for undo; installed machine state outside the worktree, not a T-claimable work path',
    ('coordinator_core', 'install/settings_home_cutover.py', '_archive_journal', 'os.replace', 'os.replace(src, dest / name)', 1): 'settings-home cutover moves journal files and project dirs between the legacy and new per-user settings directories, journaled for undo; machine-local settings state outside every worktree, not a T-claimable work path',
    ('coordinator_core', 'install/settings_home_cutover.py', '_carry_projects', 'os.rename', 'os.rename(src, dest)', 1): 'settings-home cutover moves journal files and project dirs between the legacy and new per-user settings directories, journaled for undo; machine-local settings state outside every worktree, not a T-claimable work path',
    ('coordinator_core', 'install/settings_home_cutover.py', '_fold_dir', 'os.rename', 'os.rename(src, dest)', 1): 'settings-home cutover moves journal files and project dirs between the legacy and new per-user settings directories, journaled for undo; machine-local settings state outside every worktree, not a T-claimable work path',
    ('coordinator_core', 'install/settings_home_cutover.py', '_restore_projects', 'os.rename', 'os.rename(src, dest)', 1): 'settings-home cutover moves journal files and project dirs between the legacy and new per-user settings directories, journaled for undo; machine-local settings state outside every worktree, not a T-claimable work path',
    ('coordinator_core', 'install/tests/test_door_install_manifest.py', '_apply_with_displacement', 'os.replace', "os.replace(b / 'door.exe', stale)", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'install/tests/test_door_install_manifest.py', 'test_cross_bin_cleanup_with_unrelated_id_at_owned_stale_path_is_identity_mismatch', 'os.replace', 'os.replace(impostor, path)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'install/tests/test_door_install_undo_stale_restore.py', 'swap', 'os.replace', 'os.replace(other, path)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'install/tests/test_door_install_undo_stale_restore.py', 'test_cleanup_with_unrelated_file_id_at_owned_stale_path_is_identity_mismatch', 'os.replace', 'os.replace(impostor, residual)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'install/tests/test_door_install_undo_stale_restore.py', 'test_cross_bin_cleanup_with_unrelated_id_at_owned_stale_path_is_identity_mismatch', 'os.replace', 'os.replace(impostor, residual)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'install/tests/test_host_doctrine_slots.py', 'test_apply_slots_falls_back_to_a_legacy_live_claude', 'Path.rename', "(box['live'] / 'AGENTS.md').rename(box['live'] / 'CLAUDE.md')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'install/tests/test_host_install_grok.py', 'test_a_moved_non_legacy_source_does_not_touch_marketplaces', 'shutil.move', 'shutil.move(str(old), str(new))', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/dispatch_emit/ask_fanout.py', '_fanout_sizings', 'os.replace', 'os.replace(src, dest)', 1): 'publishes staged sizing stamps and the parent record through a FanoutLedger that claims each destination before the replace and rolls the whole fanout back on failure; ledger-owned run bookkeeping, not a session-claimed work file',
    ('coordinator_core', 'ops/dispatch_emit/ask_fanout.py', '_fanout_sizings', 'os.replace', 'os.replace(src, dest)', 2): 'publishes staged sizing stamps and the parent record through a FanoutLedger that claims each destination before the replace and rolls the whole fanout back on failure; ledger-owned run bookkeeping, not a session-claimed work file',
    ('coordinator_core', 'ops/dispatch_emit/land_resume.py', '_park_in_place', 'os.rename', 'os.rename(src, dst)', 1): 'resumable-landing queue entry flipped between its `.pending` and `.claimed` names so a notice rewrite runs under a claim; engine queue bookkeeping under the warm runtime dir, never a T-claimed work path',
    ('coordinator_core', 'ops/dispatch_emit/land_resume.py', '_park_in_place', 'os.replace', 'os.replace(dst, src)', 1): 'resumable-landing queue entry flipped between its `.pending` and `.claimed` names so a notice rewrite runs under a claim; engine queue bookkeeping under the warm runtime dir, never a T-claimed work path',
    ('coordinator_core', 'ops/dispatch_emit/post_commit_observation.py', 'discharge', 'os.replace', 'os.replace(staging, match.path)', 1): 'atomic staging -> record publish of an engine post-commit observation record that discharge just rewrote; engine run bookkeeping, never a T-claimed work path',
    ('coordinator_core', 'ops/dispatch_emit/tests/test_land_run_index_cache_scope_cas.py', 'rewrite_by_rename', 'os.replace', 'os.replace(staged, index)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/dispatch_emit/tests/test_paused_runs_orphaned_refire.py', '_minted_entry', 'os.rename', 'os.rename(spool.entry_path(str(repo), spool_id), spool.entry_path(str(repo), spool_id, spool.MINTED_SUFFIX))', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/dispatch_emit/tests/test_recovery_root_missing_park.py', 'test_a_transiently_missing_root_keeps_its_queued_entry_and_resumes_once_the_root_returns', 'Path.rename', 'moved.rename(root)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/dispatch_emit/tests/test_recovery_root_missing_park.py', 'test_a_transiently_missing_root_keeps_its_queued_entry_and_resumes_once_the_root_returns', 'Path.rename', 'root.rename(moved)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/dispatch_emit/tests/test_stage_wait_status.py', 'test_a_withdrawal_is_terminal_with_a_reason_and_no_fire', 'os.rename', 'os.rename(record.entry_path(str(repo), sid, record.WITHDRAWN_SUFFIX), record.entry_path(str(repo), sid, record.LEGACY_WITHDRAWN_SUFFIX))', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/scratch_delete.py', 'delete_under_scratch_root', 'os.rename', 'os.rename(target, doomed)', 1): 'renames a path strictly inside paths.scratch_root to a sibling tombstone before removing it in-process; a delete, not a relocation, and scratch is never in the git index',
    ('coordinator_core', 'ops/workflow_fire/fire.py', '_replace_receipt', 'os.replace', 'os.replace(source, target)', 1): 'atomic replace of a workflow fire receipt by its staged copy (retried on Windows sharing errors); engine receipt state, never a T-claimed work path',
    ('coordinator_core', 'ops/workflow_fire/tests/test_fire_owner_index.py', 'publish', 'os.replace', "os.replace(staged, registry / 'owned.json')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/workflow_fire/tests/test_fire_owner_index.py', 'publish', 'os.replace', "os.replace(tmp_path / 'legacy.json', registry / 'legacy.json')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/workflow_fire/tests/test_fire_owner_index.py', 'test_maintenance_reads_only_changed_receipts_after_a_sealed_scan', 'os.replace', "os.replace(tmp_path / 'changed-pending.json', tmp_path / 'changed.json')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/workflow_fire/tests/test_fire_owner_index.py', 'test_old_writer_receipt_invalidates_prepared_coverage', 'os.replace', "os.replace(tmp_path / 'new.json', registry / 'new.json')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/workflow_fire/tests/test_issued_submit_deadline_e2e.py', 'test_approval_is_pinned_to_opened_private_member', 'Path.rename', "member.rename(tmp_path / 'replacement.json')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/workflow_fire/tests/test_ntfs_receipt_owners.py', 'test_prepared_status_finds_old_writer_same_name_replacement', 'os.replace', 'os.replace(staged, path)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/workflow_fire/tests/test_session_runs.py', 'test_unreliable_directory_stamp_reads_replaced_receipt_without_the_index', 'os.replace', 'os.replace(staged, path)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/dispatch_emit/tests/test_clean_overlay_rotated_dispatch_report.py', '_print_then_rotate', 'Path.rename', '(root / REPORT).rename(root / ROTATED)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'tests/test_engine_landing.py', 'test_moved_tracks_the_unit_directory_inode', 'os.rename', "os.rename(staged / 'coordinator_core', unit)", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'tests/test_engine_landing.py', 'test_moved_tracks_the_unit_directory_inode', 'os.rename', "os.rename(unit, tmp_path / 'old')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'tests/test_engine_landing.py', 'test_moved_when_unit_directory_absent', 'os.rename', "os.rename(tmp_path / 'coordinator_core', tmp_path / 'gone')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'tests/test_engine_landing_gate.py', 'test_finder_ignores_other_names_even_when_moved', 'os.rename', "os.rename(root / 'coordinator_core', root / 'old')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'tests/test_engine_landing_gate.py', 'test_finder_refuses_package_submodule_after_the_tree_moves', 'os.rename', "os.rename(root / 'coordinator_core', root / 'old')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'tui_status/status_read_scale.py', '_replace_trials', 'os.replace', "os.replace(staging / 'f-own.json', registry / 'f-own.json')", 1): 'status read-scale measurement swaps a synthetic fire receipt staged in its own scratch repo onto the registry name; measurement fixture state, not a T-claimable work path',
    ('coordinator_core', 'walk_leg/lease.py', '_reap', 'os.replace', 'os.replace(path, tomb)', 1): "renames a dead holder's lease file to a tomb name before unlinking it so a live holder's fresh lease is never removed; lease state, not a T-claimable work path",
    ('coordinator_core', 'warm/tests/test_landing_refusal.py', '_dispatch', 'Path.rename', "(root / 'coordinator_core').rename(root / 'old_unit')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'warm/tests/test_landing_refusal.py', '_moved_root', 'Path.rename', "(root / 'coordinator_core').rename(root / 'old_unit')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'warm/tests/test_push_cadence_memo_push_pending.py', '_retire_root', 'Path.rename', "world['recv'].rename(current)", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'warm/tests/test_warm_recovery_hold_nonenroll.py', 'test_the_warm_drain_of_a_transiently_missing_root_keeps_the_queued_ask_and_creates_no_directory', 'Path.rename', 'moved.rename(root)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'warm/tests/test_warm_recovery_hold_nonenroll.py', 'test_the_warm_drain_of_a_transiently_missing_root_keeps_the_queued_ask_and_creates_no_directory', 'Path.rename', 'root.rename(moved)', 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_percolate_round_dest_root_override.py', '_take_live_away', 'Path.rename', "repos.live.rename(repos.live.with_name(repos.live.name + '-moved-aside'))", 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_router_discovery_cost.py', 'go', 'os.replace', 'os.replace(replacement, changed)', 1): _TMP_FIXTURE_REASON,
    ('bin', 'tests/test_unimatrix_vibe_delivery_status.py', 'test_a_replaced_or_shrunk_journal_rebuilds_the_receipts', 'Path.replace', 'replacement.replace(journal)', 1): _TMP_FIXTURE_REASON,
    ('bin', 'output-tree-migrate.py', '_replace_index', 'os.replace', 'os.replace(fresh, index)', 1): "publishes the tree's REDIRECTS.md from a sibling temp file; the path itself does not move, so a claim on it stays",
    ('bin', 'output-tree-migrate.py', '_write_moves', 'os.replace', 'os.replace(root / new, root / old)', 1): "undoes this run's own renames when git rejects the index write; each entry returns to the path its claim names",
    ('bin', 'output-tree-migrate.py', 'apply_moves', 'os.replace', 'os.replace(root / old, root / new)', 1): 'moves a clean, committed entry of a record tree into its month folder; plan_tree skips every entry with uncommitted changes or named by a live run, REDIRECTS.md names the new path, and the move is staged in the same run',
    ('bin', 'tests/test_output_tree_migrate_preflight.py', 'test_nothing_is_written_through_a_symlink', 'Path.rename', "(repo / 'docs/plans').rename(outside / 'plans')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/tests/test_normalize_claimed_frontmatter.py', 'test_main_finds_reviews_flat_in_a_month_folder_and_after_a_move', 'Path.rename', "(reviews / 'moved.md').rename(reviews / '2026-06' / 'moved.md')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/tests/test_requirement_register.py', 'test_stall_report_follows_a_sizing_that_moved_into_its_month_folder', 'Path.rename', "(home / 's.yaml').rename(home / '2026-09' / 's.yaml')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'rulings/tests/test_store.py', 'test_apm_rulings_are_read_flat_sharded_and_after_a_move', 'Path.rename', "flat.rename(flat.parent / '2026-11' / flat.name)", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'session/tests/test_output_tree_layout.py', 'test_run_folder_resolves_flat_sharded_and_moved', 'Path.rename', '(tmp_path / folder).rename(tmp_path / sharded)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'session/tests/test_output_tree_layout.py', 'test_run_folder_resolves_flat_sharded_and_moved', 'Path.rename', "(tmp_path / sharded).rename(tmp_path / 'state/run-evidence/kept/x')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'tests/test_review_health_month_shards.py', 'test_query_reads_flat_sharded_and_moved_records', 'Path.rename', "(base / f'2026-01-03-moved{suffix}').rename(base / '2026-01' / f'2026-01-03-moved{suffix}')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/test_cruft_sweep_warp_prompts.py', 'test_nothing_is_deleted_through_a_link_or_junction', 'Path.rename', 'linked.rename(outside)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/tests/test_warp_consumed_cleanup.py', 'swap', 'Path.rename', 'run_dir.rename(outside)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/tests/test_warp_consumed_cleanup.py', 'test_a_link_or_junction_is_refused_and_named_and_nothing_outside_is_deleted', 'Path.rename', "(home / 'ask-untracked').rename(outside)", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'ops/tests/test_warp_consumed_cleanup.py', 'test_a_link_or_junction_is_refused_and_named_and_nothing_outside_is_deleted', 'Path.rename', 'home.rename(outside)', 1): _TMP_FIXTURE_REASON,
    ('bin', 'warm-idle-cpu-measure.py', 'strip_live_ids', 'Path.rename', 'path.rename(target)', 1): "renames files in the measurement's own scratch copy of the state records, never a live or claimable path",
    ('coordinator_core', 'ops/workflow_fire/tests/test_headless_idempotent.py', 'test_legacy_ask_continuation_requires_route_before_spawn', 'Path.rename', 'original.rename(script)', 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'architecture_survey/tests/test_file_index_regen.py', 'test_delta_writes_the_same_bytes_as_a_rebaseline', 'Path.rename', "(repo / 'coordinator_core/ops/memo/m.py').rename(repo / 'coordinator_core/ops/memo/renamed.py')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'benchmarks/register_stall_report_budget.py', '_measure', 'os.replace', 'os.replace(aside, index)', 1): "sets the stall index aside and puts it back around a cold measurement in the same call; benchmark-only, no path ends up moved",
    ('coordinator_core', 'benchmarks/register_stall_report_budget.py', '_measure', 'os.replace', 'os.replace(index, aside)', 1): "sets the stall index aside and puts it back around a cold measurement in the same call; benchmark-only, no path ends up moved",
    ('coordinator_core', 'percolate/parity_tree.py', 'claim', 'os.rename', 'os.rename(slot, dest)', 1): "moves a parity scratch tree between its kept slot and a run's work dir, both under the scratch root outside the worktree",
    ('coordinator_core', 'percolate/parity_tree.py', 'keep', 'os.rename', 'os.rename(dest, slot)', 1): "moves a parity scratch tree between its kept slot and a run's work dir, both under the scratch root outside the worktree",
    ('coordinator_core', 'percolate/test_transform_parity.py', '_mem_sweep', 'Path.replace', 'index.replace(found)', 1): '`index` is the in-memory sweep index; `.replace` swaps its entries and relocates no file',
    ('coordinator_core', 'percolate/tests/test_private_name_scan.py', 'test_scan_tree_with_verdicts_still_judges_the_path_and_misses_a_changed_file', 'Path.rename', "(root / 'a.txt').rename(renamed)", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'warm/roll_request.py', '_withdraw', 'os.rename', "os.rename(directory / f'{request_id}.request', withdrawn)", 1): 'claims or withdraws a roll request file under the machine-local registry dir, never a claimable work path',
    ('coordinator_core', 'warm/roll_request.py', 'serve', 'os.rename', "os.rename(request, directory / f'{request_id}.taken')", 1): 'claims or withdraws a roll request file under the machine-local registry dir, never a claimable work path',
    ('coordinator_core', 'warm/tests/test_roll_request.py', 'claim', 'os.rename', "os.rename(tmp_path / f'{rid}.request', tmp_path / f'{rid}.taken')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'warm/tests/test_roll_request.py', 'claim_then_lose', 'os.rename', "os.rename(directory / f'{request_id}.request', directory / f'{request_id}.taken')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'warm/tests/test_roll_request.py', 'take', 'os.rename', "os.rename(req, tmp_path / f'{req.stem}.taken')", 1): _TMP_FIXTURE_REASON,
    ('coordinator_core', 'percolate/test_transform_parity.py', '_discard_kept_tree', 'os.rename', 'os.rename(slot, doomed)', 1): "renames an expired kept parity tree under the scratch root, outside the worktree, before deleting it",
    ('coordinator_core', 'warm/pytest_basetemp_sweep.py', 'sweep_once', 'os.rename', 'os.rename(path, doomed)', 1): "renames a dead pytest run folder under the OS temp dir, outside the worktree, before deleting it",
}

_METHODS = {"move", "rename", "replace"}


_GITIGNORED_SCRATCH_GLOBS = ("*.wip.*.bak", "*.your-wip.*.bak")
"""Patterns from the repo's own ``.gitignore`` (its ``*.wip.*.bak`` /
``*.your-wip.*.bak`` lines) for editor/session scratch backup files that can
land beside real source on a shared, concurrently-edited tree. This is a raw
filesystem walk, not ``git ls-files``, so without this filter a peer
session's untracked scratch backup reads as a real module and gets AST-
parsed for relocation calls -- it is never a real call site, just a stale
copy of one that already has (or will have) its own real-file finding."""


def _iter_files(root: Path):
    import fnmatch

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in filenames:
            if any(fnmatch.fnmatch(fn, pat) for pat in _GITIGNORED_SCRATCH_GLOBS):
                continue
            yield Path(dirpath) / fn


def _build_alias_map(tree: ast.Module) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Return (module_aliases, func_aliases) from this module's own
    ``import``/``from ... import`` statements.

    ``module_aliases`` maps a local name to the module it refers to
    (``"shutil"`` or ``"os"``) -- covers ``import shutil``, ``import shutil
    as sh``, ``import os as _os``. ``func_aliases`` maps a local name to a
    kind string directly, for a name bound to the function object itself --
    covers ``from shutil import move``, ``from os import rename as rn``.
    """
    module_aliases: Dict[str, str] = {}
    func_aliases: Dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("shutil", "os"):
                    module_aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.module == "shutil":
                for alias in node.names:
                    if alias.name == "move":
                        func_aliases[alias.asname or alias.name] = "shutil.move"
            elif node.module == "os":
                for alias in node.names:
                    if alias.name in ("rename", "replace"):
                        func_aliases[alias.asname or alias.name] = f"os.{alias.name}"
    return module_aliases, func_aliases


_MODULE_LEVEL = "<module>"
"""Sentinel enclosing-function name for a call that sits outside any
`def`/`async def` -- a module-level allow-list key never crashes on
``None``/empty-string, and stays visually distinct from any real
function name."""


def _find_enclosing_scope(tree: ast.AST, lineno: int) -> List[ast.stmt]:
    """Statement list of the innermost function containing `lineno`, else
    module body -- ported from ``test_no_bare_argv0_script_launch``'s
    identically-named helper."""
    best = None

    class _Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            nonlocal best
            if node.lineno <= lineno <= (node.end_lineno or node.lineno):
                best = node.body
            self.generic_visit(node)

        visit_AsyncFunctionDef = visit_FunctionDef

    _Visitor().visit(tree)
    return best if best is not None else list(getattr(tree, "body", []))


def _find_enclosing_function_name(tree: ast.AST, lineno: int) -> str:
    """Name of the innermost function containing `lineno`, or
    `_MODULE_LEVEL` if `lineno` sits outside every `def`/`async def`.

    Same descent rule as `_find_enclosing_scope` (innermost match wins),
    returning the function's name instead of its statement list -- this is
    the allow-list key's function component. A function *rename* changes
    this value and so is meant to fail the drift test (a rename is a real
    semantic change worth re-ratifying); a line shift anywhere else in the
    file does not touch it.
    """
    best = None

    class _Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            nonlocal best
            if node.lineno <= lineno <= (node.end_lineno or node.lineno):
                best = node.name
            self.generic_visit(node)

        visit_AsyncFunctionDef = visit_FunctionDef

    _Visitor().visit(tree)
    return best if best is not None else _MODULE_LEVEL


def _find_assignment(scope_stmts: List[ast.stmt], name: str, before_lineno: int) -> Optional[ast.stmt]:
    """Nearest preceding simple `name = ...` in `scope_stmts` -- ported from
    ``test_no_bare_argv0_script_launch``'s identically-named helper."""
    candidates = []
    wrapper = ast.Module(body=scope_stmts, type_ignores=[])
    for stmt in ast.walk(wrapper):
        if isinstance(stmt, ast.Assign) and stmt.lineno < before_lineno:
            for t in stmt.targets:
                if isinstance(t, ast.Name) and t.id == name:
                    candidates.append(stmt)
    if not candidates:
        return None
    candidates.sort(key=lambda s: s.lineno)
    return candidates[-1]


def _resolve_module_base(
    node: ast.AST,
    tree: ast.AST,
    before_lineno: int,
    module_aliases: Dict[str, str],
    depth: int = 0,
) -> Optional[str]:
    """Trace a `Name` node back through local reassignment (`m = shutil`) to
    decide whether it ultimately refers to the `shutil` or `os` module
    object. Depth-limited the same way the house pattern's `_classify` is."""
    if depth > 5 or not isinstance(node, ast.Name):
        return None
    if node.id in module_aliases:
        return module_aliases[node.id]
    if node.id in ("shutil", "os"):
        return node.id
    scope = _find_enclosing_scope(tree, before_lineno)
    assign = _find_assignment(scope, node.id, before_lineno)
    if assign is None or getattr(assign, "value", None) is None:
        return None
    return _resolve_module_base(assign.value, tree, assign.lineno, module_aliases, depth + 1)


def _classify_call(
    node: ast.Call,
    tree: ast.Module,
    module_aliases: Dict[str, str],
    func_aliases: Dict[str, str],
) -> str | None:
    """Return a kind string ("shutil.move" | "os.rename" | "os.replace" |
    "Path.rename" | "Path.replace") if `node` is a relocation call this
    guard cares about, else None."""
    f = node.func

    # A direct from-import binding of the function itself:
    # `from shutil import move; move(a, b)`.
    if isinstance(f, ast.Name) and f.id in func_aliases:
        return func_aliases[f.id]

    if not isinstance(f, ast.Attribute) or f.attr not in _METHODS:
        return None

    base = _resolve_module_base(f.value, tree, node.lineno, module_aliases)
    if base == "shutil" and f.attr == "move":
        return "shutil.move"
    if base == "os" and f.attr == "rename":
        return "os.rename"
    if base == "os" and f.attr == "replace":
        return "os.replace"

    # Bare `.rename(...)` / `.replace(...)` -- ambiguous at the syntax level
    # (str.replace, dict-like .replace, pandas .rename, ...) without type
    # inference. Narrow to Path.rename(target)/Path.replace(target)'s exact
    # call shape: exactly one positional argument and no keywords, OR the
    # single-keyword form `target=...`. str.replace always takes >= 2
    # positional arguments, so neither shape ever matches it.
    if f.attr in ("rename", "replace"):
        if len(node.args) == 1 and not node.keywords:
            return f"Path.{f.attr}"
        if not node.args and len(node.keywords) == 1 and node.keywords[0].arg == "target":
            return f"Path.{f.attr}"

    return None


_TMP_NAME_RE = re.compile(r"tmp|temp|scratch", re.IGNORECASE)
_PATH_WRAPPERS = {"str", "fspath", "Path"}


def _find_enclosing_function_node(tree: ast.AST, lineno: int):
    """Innermost `def`/`async def` node containing `lineno`, else None."""
    best = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.lineno <= lineno <= (node.end_lineno or node.lineno):
                if best is None or node.lineno >= best.lineno:
                    best = node
    return best


def _is_tmp_publish(node: ast.Call, tree: ast.Module, kind: str) -> bool:
    """True for the temp-file-then-rename publish: an `os.rename`/`os.replace`/
    `Path.rename`/`Path.replace` whose SOURCE is a temp-named local the
    enclosing function itself bound (an assignment, `with ... as`, or unpack --
    never a parameter). Such a file did not exist before the function wrote it,
    so no touch-claim can name it and nothing strands. `shutil.move` is never
    recognized (it can cross a device, so it is not an atomic publish)."""
    if kind == "shutil.move":
        return False
    if kind.startswith("Path."):
        src = node.func.value if isinstance(node.func, ast.Attribute) else None
    else:
        src = node.args[0] if node.args else None
    while (
        isinstance(src, ast.Call)
        and len(src.args) == 1
        and not src.keywords
        and (
            (isinstance(src.func, ast.Name) and src.func.id in _PATH_WRAPPERS)
            or (isinstance(src.func, ast.Attribute) and src.func.attr in _PATH_WRAPPERS)
        )
    ):
        src = src.args[0]
    if not isinstance(src, ast.Name) or not _TMP_NAME_RE.search(src.id):
        return False
    func = _find_enclosing_function_node(tree, node.lineno)
    if func is None:
        return False
    params = {a.arg for a in ast.walk(func.args) if isinstance(a, ast.arg)}
    if src.id in params:
        return False
    return any(
        isinstance(n, ast.Name) and n.id == src.id and isinstance(n.ctx, ast.Store)
        for n in ast.walk(func)
    )


def _scan_root(root: Path) -> List[Tuple[str, str, int, int, str, str]]:
    """Return `(relpath, enclosing_function, lineno, col_offset, kind,
    call_signature)` for every relocation call site found under `root`,
    un-ordinalled -- `_scan_all` below groups these by `(root, relpath,
    enclosing_function, kind, call_signature)` and assigns the residual
    ordinal (rank in `(lineno, col_offset)` order, within one same-signature
    sub-group) once, across both roots. `call_signature` is `ast.unparse` of
    the call node itself -- the call's own text, not its position, is what
    makes this key stable under an unrelated insertion (see `_scan_all`)."""
    findings: List[Tuple[str, str, int, int, str, str]] = []
    for path in _iter_files(root):
        try:
            src = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        # Broad on purpose: the method name itself ("move"/"rename"/
        # "replace") is always present as text regardless of whether the
        # call reaches it via a bare `shutil.move` literal or an aliased/
        # from-imported binding -- narrower literal tokens (`"shutil.move"`,
        # `"os.rename"`) would re-open the exact aliasing blind spot this
        # scan closes.
        if not any(tok in src for tok in ("move", "rename", "replace")):
            continue
        try:
            tree = ast.parse(src, filename=str(path))
        except SyntaxError:
            continue
        rel = path.relative_to(root).as_posix()
        module_aliases, func_aliases = _build_alias_map(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                kind = _classify_call(node, tree, module_aliases, func_aliases)
                if kind is not None and not _is_tmp_publish(node, tree, kind):
                    func_name = _find_enclosing_function_name(tree, node.lineno)
                    try:
                        sig = ast.unparse(node)
                    except Exception:
                        # Best-effort only -- an unparseable call node still
                        # needs a signature to key on; fall back to its
                        # position so it still surfaces as a real (if oddly
                        # labelled) finding rather than vanishing silently.
                        sig = f"<unparseable@{node.lineno}:{node.col_offset}>"
                    findings.append((rel, func_name, node.lineno, node.col_offset, kind, sig))
    return findings


@functools.lru_cache(maxsize=1)  # one tree scan shared by the three guards; callers only read
def _scan_all() -> Dict[Tuple[str, str, str, str, str, int], str]:
    """Return `{(root-name, relpath, enclosing_function, kind,
    call_signature, ordinal): kind}` for every relocation call site found
    across both scan roots.

    Identity is the call's own text (`call_signature`, an `ast.unparse` of
    the call node), NOT a position-derived ordinal -- adding, removing, or
    reordering ANY other call anywhere in the group never touches an
    existing entry's key, because no key depends on its neighbours. `ordinal`
    is a narrow residual that only disambiguates two-or-more BYTE-IDENTICAL
    calls (same `call_signature`) inside one `(root, relpath,
    enclosing_function, kind)` group -- genuinely interchangeable calls by
    construction, so sharing one allow-list reason across them is
    acceptable. Inserting a new same-signature call between two identical
    existing ones still has the old insertion hazard *within that narrow
    sub-group only*; `test_group_membership_change_forces_full_group_re_
    review` below closes that residual by failing the WHOLE
    `(root, relpath, function, kind)` group loud the moment its call-site
    membership changes at all, rather than trusting the ordinal alone.
    """
    per_group: Dict[Tuple[str, str, str, str], List[Tuple[int, int, str]]] = {}
    for root in _SCAN_ROOTS:
        for rel, func_name, lineno, col, kind, sig in _scan_root(root):
            per_group.setdefault((root.name, rel, func_name, kind), []).append((lineno, col, sig))

    found: Dict[Tuple[str, str, str, str, str, int], str] = {}
    for (root_name, rel, func_name, kind), entries in per_group.items():
        sig_rank: Dict[str, int] = {}
        for lineno, col, sig in sorted(set(entries), key=lambda e: (e[0], e[1])):
            sig_rank[sig] = sig_rank.get(sig, 0) + 1
            found[(root_name, rel, func_name, kind, sig, sig_rank[sig])] = kind
    return found


def _group_key(entry_key: Tuple[str, str, str, str, str, int]) -> Tuple[str, str, str, str]:
    """The `(root, relpath, function, kind)` group a full 6-tuple key
    belongs to -- drops `call_signature`/`ordinal`, the two components that
    vary within one group. Used by the group-membership guard below."""
    root, rel, func, kind, _sig, _ordinal = entry_key
    return (root, rel, func, kind)


def test_no_relocation_outside_the_reasoned_allowlist():
    """Every raw shutil.move/os.rename/os.replace/Path.rename/Path.replace
    call site outside coordinator_core.session.scope.relocate_touched_path
    must already be a reasoned entry in `_ALLOWED` -- any other hit is a new
    (or reintroduced) call site that can silently strand a touch-claim on
    relocation."""
    found = _scan_all()
    unexpected = set(found.keys()) - set(_ALLOWED.keys())
    assert not unexpected, (
        "Call coordinator_core.session.scope."
        "relocate_touched_path(session_id, src_rel, dst_rel, cwd=...) "
        "instead of moving/renaming the path directly (it performs the move "
        "AND re-declares any T-claim held on the source onto the "
        "destination, so a relocated file never falls out of the "
        "safe-commit offer) -- new raw relocation call site(s) detected "
        "outside the reasoned allow-list:\n"
        + "\n".join(
            f"  {root}/{rel} in {func}() [{kind}, {sig!r}#{ordinal}] -- {kind}"
            for (root, rel, func, kind, sig, ordinal), kind in sorted(found.items())
            if (root, rel, func, kind, sig, ordinal) in unexpected
        )
    )


def test_allowlist_has_not_gone_stale():
    """If an allow-listed relocation call site is migrated onto
    relocate_touched_path (or otherwise removed), its allow-list entry must
    be removed in the same change -- otherwise the allow-list silently
    drifts from what is actually still a raw call, and a future regression
    reintroduced at that same line would be masked by a stale entry."""
    found_keys = set(_scan_all().keys())
    stale = set(_ALLOWED.keys()) - found_keys
    assert not stale, (
        "Allow-list entries no longer match a real relocation call site -- "
        "remove them from _ALLOWED (the call appears migrated, removed, its "
        "enclosing function renamed, or its own arguments changed):\n"
        + "\n".join(
            f"  {root}/{rel} in {func}() [{kind}, {sig!r}#{ordinal}]"
            for root, rel, func, kind, sig, ordinal in sorted(stale)
        )
    )


def test_allowlist_entries_carry_a_reason():
    """Grandfather-list discipline: every entry must carry a real,
    non-empty one-line reason. A test that can be silenced by appending a
    bare path with an empty string is not a guard."""
    empty = [key for key, reason in _ALLOWED.items() if not reason or not reason.strip()]
    assert not empty, (
        "These allow-list entries carry no reason -- every entry must state "
        "why the relocation there is safe (or, for a documented residual, "
        "why it is knowingly not yet migrated):\n"
        + "\n".join(
            f"  {root}/{rel} in {func}() [{kind}, {sig!r}#{ordinal}]"
            for root, rel, func, kind, sig, ordinal in sorted(empty)
        )
    )


def test_group_membership_change_forces_full_group_re_review():
    """Belt-and-braces on top of the call-signature key: if the SET of
    matching calls in any `(root, relpath, function, kind)` group differs at
    all from what `_ALLOWED` records for that group, every entry in that
    group must fail -- not just the ones whose own key changed.

    Without this, the narrow same-signature ordinal residual (see `_scan_all`
    docstring) could still, in principle, silently re-key an entry within its
    own signature sub-group. This guard makes that structurally impossible:
    a false re-ratification costs one extra reading of an unchanged site: a
    silently re-mapped allow-list entry is a permanent, invisible exemption.
    Fail loud toward re-ratification, always.
    """
    found = _scan_all()
    found_groups: Dict[Tuple[str, str, str, str], set] = {}
    for key in found:
        found_groups.setdefault(_group_key(key), set()).add(key)
    allowed_groups: Dict[Tuple[str, str, str, str], set] = {}
    for key in _ALLOWED:
        allowed_groups.setdefault(_group_key(key), set()).add(key)

    mismatched_groups = {
        group
        for group in set(found_groups) | set(allowed_groups)
        if found_groups.get(group, set()) != allowed_groups.get(group, set())
    }
    affected_entries = {
        key for key in _ALLOWED if _group_key(key) in mismatched_groups
    }
    assert not affected_entries, (
        "The set of relocation call sites in these (root, relpath, function, "
        "kind) groups no longer matches _ALLOWED exactly -- every entry in "
        "an affected group must be re-reviewed and re-keyed, even entries "
        "whose own call_signature/ordinal did not change, because a "
        "membership change anywhere in the group means at least one entry's "
        "assumptions about its neighbours are now stale:\n"
        + "\n".join(
            f"  group {group}"
            for group in sorted(mismatched_groups)
        )
    )


def test_ordinal_insertion_does_not_silently_reassign_an_approved_entry():
    """Regression test for the reviewer-confirmed defect: reproduce two
    allow-listed calls in one function, insert a third same-kind call
    BETWEEN them, and assert the guard does not silently accept the new call
    under either original entry's key.

    Under the OLD positional-ordinal scheme this failed silently: A(1),
    B(2) plus an inserted C between them re-sorted to A(1), C(2), B(3) --
    ordinal 2's key already existed (B's, with B's reason), so it now
    silently referred to C with zero re-review, while unchanged B was
    misreported as a brand-new site under ordinal 3. Keying on the call's
    own `ast.unparse` text instead of position means C's insertion changes
    NOTHING about A's or B's keys -- this test proves that directly, without
    relying on the production `_ALLOWED` table or scan roots at all.
    """
    src_before = (
        "def f(a, b, c):\n"
        "    shutil.move(a, 'first')\n"
        "    shutil.move(b, 'second')\n"
    )
    src_after_insertion = (
        "def f(a, b, c):\n"
        "    shutil.move(a, 'first')\n"
        "    shutil.move(c, 'inserted')\n"
        "    shutil.move(b, 'second')\n"
    )

    def _scan_signatures(src: str) -> Dict[Tuple[str, int], str]:
        tree = ast.parse(src)
        module_aliases, func_aliases = _build_alias_map(tree)
        out: Dict[Tuple[str, int], str] = {}
        rank: Dict[str, int] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                kind = _classify_call(node, tree, module_aliases, func_aliases)
                if kind is not None:
                    sig = ast.unparse(node)
                    rank[sig] = rank.get(sig, 0) + 1
                    out[(sig, rank[sig])] = kind
        return out

    before = _scan_signatures(src_before)
    after = _scan_signatures(src_after_insertion)

    # Both pre-existing calls' keys are untouched by the insertion -- this is
    # the property the old ordinal scheme violated.
    for key in before:
        assert key in after, f"insertion silently removed/re-keyed {key}"
        assert after[key] == before[key]

    # The inserted call gets its OWN new key, distinct from both existing
    # entries -- it does not, and cannot, collide with either one.
    inserted_keys = set(after) - set(before)
    assert inserted_keys == {("shutil.move(c, 'inserted')", 1)}


# ---------------------------------------------------------------------------
# Self-tests for the scanner itself -- prove the detector actually detects.
# ---------------------------------------------------------------------------


def _classify_src(src: str) -> List[str]:
    """Test helper: parse `src`, build its alias map, and return the kind
    for every Call node found (in source order)."""
    tree = ast.parse(src)
    module_aliases, func_aliases = _build_alias_map(tree)
    kinds = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            kinds.append(_classify_call(node, tree, module_aliases, func_aliases))
    return kinds


def test_scanner_flags_a_bare_shutil_move(tmp_path):
    src = "import shutil\ndef f(a, b):\n    shutil.move(a, b)\n"
    mod = tmp_path / "probe_mod.py"
    mod.write_text(src)
    assert _classify_src(src) == ["shutil.move"]


def test_scanner_flags_a_bare_path_rename():
    src = "def f(p, dst):\n    p.rename(dst)\n"
    assert _classify_src(src) == ["Path.rename"]


def test_scanner_flags_a_bare_path_replace():
    src = "def f(p, dst):\n    p.replace(dst)\n"
    assert _classify_src(src) == ["Path.replace"]


def test_scanner_ignores_str_replace_two_args():
    """str.replace(old, new) always takes >= 2 positional args -- the
    single-positional-arg heuristic must not flag it."""
    src = "def f(s):\n    return s.replace('a', 'b')\n"
    assert _classify_src(src) == [None]


def test_scanner_accepts_os_rename_and_os_replace():
    src = "import os\ndef f(a, b, c, d):\n    os.rename(a, b)\n    os.replace(c, d)\n"
    assert set(_classify_src(src)) == {"os.rename", "os.replace"}


def test_scanner_flags_a_from_import_move():
    """`from shutil import move; move(a, b)` used to escape entirely -- the
    aliasing blind spot this dispatch closes."""
    src = "from shutil import move\ndef f(a, b):\n    move(a, b)\n"
    assert _classify_src(src) == ["shutil.move"]


def test_scanner_flags_an_aliased_module_import():
    """`import shutil as sh; sh.move(a, b)` -- module import-alias."""
    src = "import shutil as sh\ndef f(a, b):\n    sh.move(a, b)\n"
    assert _classify_src(src) == ["shutil.move"]


def test_scanner_flags_an_aliased_os_import():
    """`import os as _os; _os.rename(a, b)` -- module import-alias for os."""
    src = "import os as _os\ndef f(a, b):\n    _os.rename(a, b)\n"
    assert _classify_src(src) == ["os.rename"]


def test_scanner_flags_a_rebound_local_name():
    """`m = shutil; m.move(a, b)` -- one level of local reassignment must
    still resolve back to the `shutil` module object."""
    src = "import shutil\ndef f(a, b):\n    m = shutil\n    m.move(a, b)\n"
    assert _classify_src(src) == ["shutil.move"]


def test_scanner_flags_path_rename_keyword_target():
    """`p.rename(target=dst)` -- the single-keyword form, previously
    excluded by the positional-only heuristic."""
    src = "def f(p, dst):\n    p.rename(target=dst)\n"
    assert _classify_src(src) == ["Path.rename"]


def test_scanner_flags_path_replace_keyword_target():
    src = "def f(p, dst):\n    p.replace(target=dst)\n"
    assert _classify_src(src) == ["Path.replace"]



def test_recognizer_accepts_a_locally_bound_tmp_publish():
    src = (
        "import os\n"
        "def f(path):\n"
        "    tmp = path + '.tmp'\n"
        "    open(tmp, 'w').close()\n"
        "    os.replace(tmp, path)\n"
    )
    tree = ast.parse(src)
    call = next(n for n in ast.walk(tree) if isinstance(n, ast.Call) and n.args and getattr(n.func, "attr", "") == "replace")
    assert _is_tmp_publish(call, tree, "os.replace")


def test_recognizer_rejects_a_tmp_named_parameter_and_a_non_tmp_source():
    tree = ast.parse("import os\ndef f(tmp, dst):\n    os.replace(tmp, dst)\n")
    call = next(n for n in ast.walk(tree) if isinstance(n, ast.Call))
    assert not _is_tmp_publish(call, tree, "os.replace")
    tree = ast.parse("import os\ndef f(dst):\n    live = dst + 'x'\n    os.replace(live, dst)\n")
    call = next(n for n in ast.walk(tree) if isinstance(n, ast.Call) and n.args)
    assert not _is_tmp_publish(call, tree, "os.replace")

@pytest.mark.parametrize("root", _SCAN_ROOTS, ids=lambda p: p.name)
def test_scan_roots_exist(root):
    """Guards against a silent no-op scan if a root gets renamed later."""
    assert root.is_dir(), f"expected scan root {root} to exist"
