"""
coordinator_core.ops — IPC operation handlers package.

Purpose: Namespace for all coordinator_core op implementations. Each sub-module
self-registers its handler(s) via register_op() at import time. Importing this
bare package NEVER populates the op-registry — registration is lazy
unconditionally, with no flag or channel to arm it: a caller must trigger a
targeted per-op import itself (see coordinator_core.ipc._lazy_import_and_lookup),
or call _eager_import_all() directly for the rare full-registration need.

Op registration list is maintained in coordinator_core/op_scopes.py::_OP_KEY_SCOPE
(coordinator_core/ipc.py:441 only imports it from there).
Replaced stale hand-enumeration (8 of 19+ ops) with a canonical
reference to _OP_KEY_SCOPE, which is kept current as each op lands.

Lazy op registration (F6 / agent-klabauter-windows-portability § C4, made unconditional
2026-08-22 — the import-path-costs-nothing sprint): dispatching a single op via
coordinator_core.invoke used to unconditionally `import coordinator_core.ops`,
which (because Python always executes a package's __init__.py in full before any
of its submodules) forced ALL ~55 op modules to compile/import to run just ONE op
— a ~150-250ms Windows cold-compile tax per invoke (no __pycache__ warm-up there).
A two-channel flag (`COORDINATOR_CORE_LAZY_OPS` env var / `sys._coordinator_core_lazy_ops`
in-process attribute) used to gate this package's eager-import block; both
channels, and the writers that armed the in-process one, are retired — every
consumer of a bare `import coordinator_core.ops` (including the ~50 test modules
that assert the registry at import time) now goes through the targeted-import path in
ipc.py instead of relying on package-init to populate the
registry as a side effect.

_eager_import_all() is exposed for callers that deliberately want full registration
(census enumerators, tests); ipc.py's registry-miss path never calls it on the
request thread — an op absent from OP_MODULE_MAP is answered not-found, and
authz/registration_quad.py and test_eager_op_modules_covers_every_register_op pin map and eager-list completeness.

Resilient-and-loud per-module import (2026-07-21 break-class fix — one op
module's ImportError used to abort ALL ~80 modules' registration in one shot;
demonstrated live when a concurrent session's single deleted symbol
(`sh_argv`, imported transitively) produced 146 pytest collection errors from
ONE missing name). _eager_import_all() now imports each module in
_EAGER_OP_MODULES independently: a single module's failure no longer prevents
the other ~79 from registering (§ resilience), but every failure is printed to
stderr immediately, by name, with the real exception (§ loudness) — see
"Negative-spec" below for the anti-pattern this deliberately avoids. Failed
modules are recorded in _POISONED_MODULES so that a later DISPATCH of one of
that module's ops (coordinator_core.ipc.dispatch_message, via OP_MODULE_MAP)
re-surfaces the ORIGINAL exception instead of a generic "Method not found" —
see coordinator_core/ipc.py's METHOD_NOT_FOUND branch for that half of the fix.

Failure-mode analysis (why this design, not a stricter one):
  - The _eager_import_all() path is the one reached by the handful of callers
    that force full registration explicitly (the census enumerators, the warm
    server's preload) — this is
    exactly the path the reported defect broke, so it MUST be resilient: one
    broken module must never take ~8000 unrelated tests down with it. Before
    2026-08-22 this was the package-init default, reached whenever neither lazy
    channel was armed; package-init now registers nothing at all.
  - The actual PRODUCTION dispatch path (the one-shot CLI, DR-215) does a
    TARGETED import via OP_MODULE_MAP — it needs no arming, since lazy is the
    only mode, and never reaches _eager_import_all(). Making package-init "fail hard"
    would not make production stricter (production doesn't take that path);
    it would only reintroduce the test-collision collapse this fix removes.
  - Production strictness instead lives at the DISPATCH boundary: an op whose
    owning module is poisoned still errors out on every call to that op — now
    with the real cause attached instead of a misleading "unknown op" — while
    ops in HEALTHY modules that used to be collaterally killed by the same
    import failure now correctly continue to work. That is a strict
    improvement over today, not added laxness: no op that worked before now
    silently no-ops, and no failure that used to be visible becomes invisible.

Spec backlink: pln-pcore-03-beachhead-coordinator-core-fecdbb § C1b
                docs/plans/2026-07-14-agent-klabauter-windows-portability.md § C4
                (2026-07-21 resilient-eager-import fix — no dedicated plan doc;
                PM-authorized same-day break-class fix, see session record)

Negative-spec (hard-won — do NOT reintroduce):
    - `try: import X\n    except ImportError: pass` (swallow-and-continue) was
      explicitly REJECTED. It trades a LOUD failure (today's total collapse)
      for a SILENT one: the module's ops just don't register, and a later
      `invoke` of one of them fails with a confusing generic "unknown op"
      instead of the real ImportError — strictly worse than collapse, because
      collapse at least tells you immediately and unambiguously. Every catch
      in this module prints the real module name + exception to stderr AND
      records it in _POISONED_MODULES so dispatch-time lookups can re-surface
      the true cause — resilience without silence.
"""

from __future__ import annotations

import importlib
import logging as _logging
import sys as _sys
import time as _time
import traceback as _traceback
from typing import Dict, List, Tuple

_logger = _logging.getLogger(__name__)

_EAGER_OP_MODULES: List[Tuple[str, str]] = [
    ("coordinator_core.ops.box_dir_census", 'registers "box.dir_census"'),
    ("coordinator_core.ops.box_root_inventory", 'registers "box.root_inventory"'),
    ("coordinator_core.ops.box_memory_admit", 'registers "box_memory.admit", "box_memory.register", "box_memory.release"'),
    ("coordinator_core.ops.codex_status", 'registers "codex_status.refresh", "codex_status.snapshot"'),
    ("coordinator_core.ops.external_session", 'registers "external_session.handle"'),
    ("coordinator_core.ops.grok_wake", 'registers "grok.wake"'),
    ("coordinator_core.ops.host_session", 'registers "host_session.handle"'),
    ("coordinator_core.ops.ping", 'registers "ping"'),
    ("coordinator_core.ops.spawn_orphan_reap", 'registers "spawn_orphans.reap"'),
    ("coordinator_core.ops.remote_engine_handle", 'registers "remote_engine.handle"'),
    ("coordinator_core.ops.invoke_from_argv", 'registers "invoke.from_argv"'),
    ("coordinator_core.ops.cutover_gate", 'registers "cutover.gate"'),
    ("coordinator_core.ops.cutover_advance", 'registers "cutover.advance"'),
    ("coordinator_core.ops.git_maintenance", 'registers "git.maintenance"'),
    (
        "coordinator_core.ops.handoff_children",
        'registers "handoff.blocked_by_dependents" (handoff.has_live_children was '
        'DELETED 2026-08-27, kill ledger K-113; the module stays eager for the '
        'surviving op and for the undecorated compute in-process callers use)',
    ),
    (
        "coordinator_core.hooks",
        "coordinator_core.hooks is ITSELF lazy (2026-08-22, mirroring this package's own "
        "C6 retirement) -- a bare import of the package registers nothing; only its own "
        "_eager_import_all() forces its 19 hooks.* ops to register. Handled as a special "
        "case in the loop below, not a plain importlib.import_module() call.",
    ),
    (
        "coordinator_core.frontmatter.schema_cli",
        'registers "schema.describe", "schema.validate" (C7 byte-parity CLI + JSON-RPC ops)',
    ),
    ("coordinator_core.ops.goal_append", 'registers "goal.append"'),
    ("coordinator_core.ops.goal_kr_status", 'registers "goal.set_kr_status"'),
    ("coordinator_core.ops.goal_close_day", 'registers "goal.close_day", "goal.close_day_apply"'),
    ("coordinator_core.orientation.regenerate_cache", 'registers "orientation.regenerate_cache"'),
    ("coordinator_core.orientation.read_cache", 'registers "orientation.read_cache"'),
    ("coordinator_core.ops.fleet.plan_handoffs", 'registers "fleet.handoffs_for_plan"'),
    ("coordinator_core.ops.fleet.work_state", 'registers "fleet.work_state"'),
    ("coordinator_core.ops.fleet.record_history", 'registers "fleet.record_history"'),
    ("coordinator_core.ops.fleet.archive_terminal_handoffs", 'registers "fleet.archive_completed_handoffs"'),
    (
        "coordinator_core.ops.fleet.prune_bugs",
        'registers "fleet.prune_closed_bugs" (P045-C5, v2 rebuild — '
        "docs/plans/2026-09-07-fleet-prune-closed-bugs-v2-rebuild.md — the "
        "module contains no reference to prune before this row; C1's "
        "SUSPENDED_OPS row removal is what makes dispatch reachable)",
    ),
    (
        "coordinator_core.ops.cascade_terminal_op",
        'registers "deliverable.cascade_terminal" (v2 rebuild, 0 spawns, one commit per run — '
        "docs/plans/2026-10-03-warp-dogfood-follow-ons.md C5, the fleet.prune_closed_bugs "
        "precedent; the library ops/deliverable_cascade.py stays undecorated for in-process callers)",
    ),
    ("coordinator_core.ops.fleet.prune_emitted", 'registers "fleet.prune_emitted_output"'),
    ("coordinator_core.ops.fleet.scratch_hygiene", 'registers "fleet.scratch_hygiene"'),
    ("coordinator_core.ops.fleet.checkout_inventory", 'registers "fleet.checkout_inventory"'),
    ("coordinator_core.ops.fleet.archive_plans", 'eager-imported for library compute; its op is killed'),
    ("coordinator_core.housekeeping.cycle", 'registers "housekeeping.cycle"'),
    ("coordinator_core.ops.fleet.capability_index", 'registers "fleet.aggregate_capability_index"'),
    ("coordinator_core.ops.fleet.sweep_status", 'registers "fleet.archive_sweep_status"'),
    ("coordinator_core.ops.fleet.archive_actioned_memos", 'registers "fleet.archive_actioned_memos"'),
    ("coordinator_core.ops.fleet.delete_superseded_decisions", 'registers "fleet.delete_superseded_decisions"'),
    ("coordinator_core.ops.fleet.memo_heal", 'registers "memo.heal_inbox"'),
    ("coordinator_core.ops.fleet.memo_migrate_group_em_inbox", 'registers "memo.migrate_group_em_inbox"'),
    ("coordinator_core.ops.fleet.mode_control", 'registers "fleet.mode_set", "fleet.mode_show"'),
    ("coordinator_core.ops.commit_anchors", 'registers "commit.anchors"'),
    ("coordinator_core.ops.session_ceremonies", "six provider-neutral session ceremony doors"),
    ("coordinator_core.ops.ceremony.commit_exec_bit", 'registers "commit.exec_bit_change"'),
    ("coordinator_core.ops.ceremony.commit_v2", 'registers "ceremony.commit_v2"'),
    ("coordinator_core.ops.push_state", 'registers "push.state"'),
    ("coordinator_core.ops.ceremony.hand_land", 'registers "ceremony.hand_land"'),
    ("coordinator_core.ops.ceremony.governed_by", 'registers "governed_by.ledger"'),
    ("coordinator_core.ops.memo_transition", 'registers "memo.transition"'),
    ("coordinator_core.ops.canvas_harvest", 'registers "canvas.harvest"'),
    ("coordinator_core.ops.daily_log", 'registers "changelog.daily_log"'),
    ("coordinator_core.ops.design_registry_lookup", 'registers "design.registry.lookup"'),
    ("coordinator_core.ops.memo_correct_note", 'registers "memo.correct_note"'),
    ("coordinator_core.ops.handoff_transition", 'registers "handoff.transition"'),
    ("coordinator_core.ops.handoff_stamp", 'registers "handoff.stamp"'),
    ("coordinator_core.ops.handoff_correct_body", 'registers "handoff.correct_body"'),
    ("coordinator_core.ops.handoff_discharge_criteria", 'registers "handoff.discharge_criteria"'),
    ("coordinator_core.ops.handoff_author_lint", 'registers "handoff.author_lint"'),
    ("coordinator_core.ops.handoff_append_session_ledger", 'registers "handoff.append_session_ledger"'),
    ("coordinator_core.ops.propagate_body", 'registers "handoff.propagate"'),
    ("coordinator_core.ops.handoff_phase_stamp", 'registers "handoff.stamp_phase"'),
    ("coordinator_core.ops.handoff_discharge_landed", 'registers "handoff.discharge_landed"'),
    ("coordinator_core.ops.dispatch_emit.terminal_commit", 'registers "dispatch.terminal_commit"'),
    ("coordinator_core.ops.dispatch_emit.land_run", 'registers "dispatch.land_run"'),
    ("coordinator_core.ops.dispatch_emit.run_close_hand_landed", 'registers "dispatch.ship_hand_landed_batons"'),
    ("coordinator_core.ops.dispatch_emit.land_blobs", 'registers "dispatch.land_blobs"'),
    ("coordinator_core.ops.dispatch_emit.docs_check_gate_op", 'registers "dispatch.docs_check_rag_gate"'),
    ("coordinator_core.ops.dispatch_emit.stage_rag_gate_op", 'registers "dispatch.stage_rag_gate"'),
    ("coordinator_core.ops.dispatch_emit.run_rag_use_op", 'registers "dispatch.run_rag_use"'),
    ("coordinator_core.ops.dispatch_emit.minted_run", 'registers "dispatch.minted_run"'),
    ("coordinator_core.ops.dispatch_emit.emit_status", 'registers "dispatch.emit_status"'),
    ("coordinator_core.ops.dispatch_emit.reemit", 'registers "dispatch.reemit"'),
    ("coordinator_core.ops.dispatch_emit.run_terminality", 'registers "dispatch.run_terminality"'),
    ("coordinator_core.ops.dispatch_emit.run_clearable", 'registers "dispatch.clearable_runs"'),
    ("coordinator_core.ops.dispatch_emit.land_credited", 'registers "dispatch.land_credited"'),
    ("coordinator_core.ops.dispatch_emit.land_remainder", 'registers "dispatch.land_verified_remainder"'),
    ("coordinator_core.ops.dispatch_emit.land_halted_run", 'registers "dispatch.land_halted_run"'),
    ("coordinator_core.ops.dispatch_emit.stage_receipts", 'registers "dispatch.write_receipt"'),
    ("coordinator_core.ops.dispatch_emit.research_belt_gate_op", 'registers "dispatch.research_belt_gate"'),
    ("coordinator_core.ops.dispatch_emit.research_belt_commission_mark_op", 'registers "dispatch.research_belt_commission_mark"'),
    ("coordinator_core.ops.dispatch_emit.grind_bookkeep", 'registers "dispatch.grind_bookkeep"'),
    ("coordinator_core.ops.dispatch_emit.live_measure_stage", 'registers "dispatch.live_measure"'),
    ("coordinator_core.ops.dispatch_emit.restore_retired_mint", 'registers "dispatch.restore_retired_mint"'),
    ("coordinator_core.ops.ceremony.close_background", 'registers "close.background"'),
    ("coordinator_core.ops.ceremony.close_review", 'registers "close.review"'),
    ("coordinator_core.ops.dispatch_emit.ask_gate", 'registers "dispatch.ask_gate"'),
    ("coordinator_core.ops.dispatch_emit.ask_stage", 'registers "dispatch.ask_stage"'),
    ("coordinator_core.ops.dispatch_emit.stage_preview_op", 'registers "dispatch.stage_preview"'),
    ("coordinator_core.ops.dispatch_emit.stage_selected_rows_op", 'registers "dispatch.stage_selected_rows"'),
    ("coordinator_core.ops.dispatch_emit.execute_selected_rows_op", 'registers "dispatch.execute_selected_rows"'),
    ("coordinator_core.ops.dispatch_emit.distinct_plan_preflight_op", 'registers "dispatch.preflight_distinct_plan"'),
    ("coordinator_core.ops.dispatch_emit.distinct_plan_bind_op", 'registers "dispatch.bind_distinct_plan"'),
    ("coordinator_core.ops.dispatch_emit.stage_bound_plan_op", 'registers "dispatch.stage_bound_plan"'),
    ("coordinator_core.ops.dispatch_emit.stage_ancestry_restore_op", 'registers "dispatch.restore_stage_ancestry"'),
    ("coordinator_core.ops.dispatch_emit.measured_rev", 'registers "dispatch.measured_rev"'),
    ("coordinator_core.hooks.claude_external_registry", 'registers "hooks.claude_external_registry"'),
    ("coordinator_core.hooks.postuse_declaration_gate", 'registers "hooks.postuse_declaration_gate"'),
    ("coordinator_core.hooks.subagent_start_unreal_training_notice", 'registers "hooks.subagent_start_unreal_training_notice"'),
    ("coordinator_core.ops.dispatch_emit.acceptance_em_receipt", 'registers "dispatch.acceptance_em_receipts"'),
    ("coordinator_core.ops.dispatch_emit.reverify_sample", 'registers "review.reverify.sample" and "review.reverify.changed_since"'),
    ("coordinator_core.ops.dispatch_emit.live_measure_stage", 'registers "dispatch.live_measure"'),
    ("coordinator_core.ops.dispatch_emit.ask_fanout", 'registers "dispatch.ask_fanout"'),
    ("coordinator_core.ops.dispatch_emit.sibling_status", 'registers "dispatch.sibling_status"'),
    ("coordinator_core.ops.dispatch_emit.fire_next_sibling", 'registers "dispatch.fire_next_sibling"'),
    ("coordinator_core.ops.dispatch_emit.stage_wait_status", 'registers "dispatch.stage_wait_status"'),
    ("coordinator_core.ops.dispatch_emit.test_result_reuse", 'registers "dispatch.test_result_reuse"'),
    ("coordinator_core.ops.dispatch_emit.xs_verify_verdict", 'registers "dispatch.xs_verify_verdict"'),
    ("coordinator_core.ops.dispatch_emit.abandoned_runs", 'registers "dispatch.reap_abandoned_runs"'),
    ("coordinator_core.ops.dispatch_emit.orphan_adopt", 'registers "dispatch.adopt_orphaned_run"'),
    ("coordinator_core.ops.dispatch_emit.dead_owner_rehome", 'registers "dispatch.rehome_dead_owner_runs"'),
    ("coordinator_core.ops.dispatch_emit.staged_stall_retract", 'registers "dispatch.retract_staged_stall"'),
    ("coordinator_core.ops.dispatch_emit.halted_rows_commit", 'registers "dispatch.commit_halted_rows"'),
    ("coordinator_core.ops.dispatch_emit.restore_evicted_op", 'registers "dispatch.restore_evicted"'),
    ("coordinator_core.ops.dispatch_emit.review_conformance_op", 'registers "dispatch.review_conformance"'),
    ("coordinator_core.ops.dispatch_emit.sizing_assemble_scouted_op", 'registers "sizing.assemble_scouted"'),
    ("coordinator_core.ops.dispatch_emit.merge_commit", 'registers "dispatch.commit_merge"'),
    ("coordinator_core.ops.dispatch_emit.slice_supersede", 'registers "dispatch.supersede_slice"'),
    ("coordinator_core.ops.dispatch_emit.halted_run_landed", 'registers "dispatch.record_halted_run_landed"'),
    ("coordinator_core.ops.dispatch_emit.halted_run_effected", 'registers "dispatch.record_halted_run_effected"'),
    ("coordinator_core.ops.dispatch_emit.halt_pauses", 'registers "dispatch.paused_runs", "dispatch.resume_paused"'),
    ("coordinator_core.ops.dispatch_emit.halted_run_superseded", 'registers "dispatch.close_halted_run_superseded"'),
    ("coordinator_core.ops.dispatch_emit.halted_run_rejected", 'registers "dispatch.close_halted_run_rejected"'),
    ("coordinator_core.ops.dispatch_emit.run_cancel_terminal", 'registers "dispatch.cancel_run"'),
    ("coordinator_core.ops.dispatch_emit.plan_base_rebind", 'registers "dispatch.rebind_plan_base"'),
    ("coordinator_core.ops.dispatch_emit.adopt_predecessor_work", 'registers "dispatch.adopt_predecessor_work"'),
    ("coordinator_core.ops.dispatch_emit.plan_checkpoints_close", 'registers "dispatch.close_plan_checkpoints"'),
    ("coordinator_core.ops.dispatch_emit.checkpoint_candidate", 'registers "dispatch.checkpoint_candidate"'),
    ("coordinator_core.ops.dispatch_emit.combined_landing", 'registers "dispatch.land_combined_index"'),
    ("coordinator_core.ops.dispatch_emit.release_run_token", 'registers "dispatch.release_run_token"'),
    ("coordinator_core.ops.dispatch_emit.restore_retired_mint", 'registers "dispatch.restore_retired_mint"'),
    ("coordinator_core.ops.dispatch_emit.halted_owner_transfer", 'registers "dispatch.transfer_halted_run_owner"'),
    ("coordinator_core.ops.dispatch_emit.release_halted_path", 'registers "dispatch.release_halted_path"'),
    ("coordinator_core.ops.dispatch_emit.path_holders", 'registers "dispatch.path_holders"'),
    ("coordinator_core.ops.dispatch_emit.checkpoint_reds", 'registers "dispatch.checkpoint_reds"'),
    ("coordinator_core.ops.dispatch_emit.requirements_ledger", 'registers "workflow.revise"'),
    ("coordinator_core.ops.dispatch_emit.run_cancel", 'registers "workflow.cancel", "workflow.cancelled_check"'),
    ("coordinator_core.ops.dispatch_emit.post_serve_verdict", 'registers "ledger.post_serve_verdict"'),
    ("coordinator_core.ops.dispatch_emit.engine_identity", 'registers "run.engine_identity"'),
    ("coordinator_core.ops.job_cancel", 'registers "job.start", "job.cancel"'),
    ("coordinator_core.ops.dispatch_emit.revise_absorb", 'registers "workflow.pending_revisions"'),
    ("coordinator_core.ops.dispatch_emit.objective_calibrate", 'registers "dispatch.objective_calibrate"'),
    ("coordinator_core.ops.dispatch_emit.objective_check", 'registers "dispatch.objective_check"'),
    ("coordinator_core.ops.dispatch_emit.objective_write", 'registers "dispatch.objective_write"'),
    ("coordinator_core.ops.handoff_backfill_claim_stamp", 'registers "handoff.backfill_claim_stamp"'),
    ("coordinator_core.ops.frontmatter_remint", 'registers "frontmatter.remint"'),
    ("coordinator_core.ops.handoff_repoint_origin", 'registers "handoff.repoint_origin"'),
    ("coordinator_core.ops.baton_supersede", 'registers "baton.supersede"'),
    ("coordinator_core.ops.baton_awaiting_gate_recheck", 'registers "baton.awaiting_gate_recheck"'),
    ("coordinator_core.ops.baton_seed_split", 'registers "baton.seed_split"'),
    ("coordinator_core.ops.goal_record_go", 'registers "goal.record_go"'),
    ("coordinator_core.ops.handoff_normalize", 'registers "handoff.normalize"'),
    ("coordinator_core.ops.artifact_adopt", 'registers "artifact.adopt"'),
    ("coordinator_core.ops.goals_match", 'registers "goal.match_candidates"'),
    ("coordinator_core.ops.plan_match", 'registers "plan.match_candidates"'),
    ("coordinator_core.ops.plan_capture_persist", 'registers "plan.persist_capture"'),
    ("coordinator_core.ops.handoff_match", 'registers "handoff.match_candidates"'),
    ("coordinator_core.ops.initiatives_serve", 'registers "initiative.serve_set"'),
    ("coordinator_core.ops.roadmap_link_stubs", 'registers "roadmap.link_stubs"'),
    ("coordinator_core.ops.roadmap_link_plan", 'registers "roadmap.link_plan"'),
    ("coordinator_core.ops.roadmap_plan_gate", 'registers "roadmap.plan_gate"'),
    ("coordinator_core.ops.roadmap_wiring_seams", 'registers "roadmap.wiring_seams"'),
    ("coordinator_core.ops.roadmap_blitz_land", 'registers "roadmap.blitz_land"'),
    ("coordinator_core.ops.roadmap_baton_backfill", 'registers "roadmap.baton_backfill"'),
    ("coordinator_core.ops.roadmap_blitz_stage", 'registers "roadmap.blitz_stage"'),
    ("coordinator_core.ops.plan_cross_plan_gate", 'registers "plan.cross_plan_gate"'),
    ("coordinator_core.ops.plan_seam_check", 'registers "plan.seam_check", "plan.seam_record"'),
    ("coordinator_core.ops.plan_seam_fix", 'registers "plan.seam_fix"'),
    ("coordinator_core.ops.plan_overlap_edges", 'registers "plan.overlap_edges"'),
    ("coordinator_core.ops.seam_baton_mint", 'registers "seam.mint_batons"'),
    ("coordinator_core.ops.plan_prep_gate", 'registers "plan.prep_gate"'),
    ("coordinator_core.ops.landing_guard_selection", 'registers "landing.guard_selection"'),
    ("coordinator_core.ops.plan_readiness_verdict", 'registers "plan.readiness_verdict"'),
    ("coordinator_core.ops.plan_set_code_done", 'registers "plan.set_code_done"'),
    ("coordinator_core.ops.plan_status_done", 'registers "plan.status_done"'),
    ("coordinator_core.ops.repo_setup", 'registers "repo.setup"'),
    ("coordinator_core.ops.plan_premise_carry", 'registers "plan.premise_scope", "plan.premise_record"'),
    ("coordinator_core.ops.plan_backfill_warp_executing", 'registers "plan.backfill_warp_executing"'),
    (
        "coordinator_core.ops.plan_repin_register",
        'registers "plan.repin_register" (2026-10-16, re-pins one plan\'s '
        '`register_claims.pins` behind a clear premise-check)',
    ),
    (
        "coordinator_core.ops.plan_apply_mechanical_repairs",
        'registers "plan.apply_mechanical_repairs"',
    ),
    ("coordinator_core.ops.plan_stamp_prepped", 'registers "plan.stamp_prepped"'),
    (
        "coordinator_core.ops.plan_reapprove_mechanical_tags",
        'registers "plan.reapprove_mechanical_tags"',
    ),
    (
        "coordinator_core.ops.plan_reapprove_reviewed_body",
        'registers "plan.reapprove_reviewed_body"',
    ),
    (
        "coordinator_core.ops.plan_record_residue_rulings",
        'registers "plan.record_residue_rulings"',
    ),
    ("coordinator_core.ops.rulings.index", 'registers "rulings.index"'),
    ("coordinator_core.ops.rulings.search", 'registers "rulings.search"'),
    ("coordinator_core.ops.rulings.gate", 'registers "rulings.gate"'),
    ("coordinator_core.ops.rulings.coverage", 'registers "rulings.coverage"'),
    ("coordinator_core.ops.rulings.challenge", 'registers "deferral.challenge"'),
    (
        "coordinator_core.ops.plan_mise_prep_probe",
        'registers "plan.mise_prep_probe", "plan.mise_upgrade_apply", '
        '"plan.mise_certify_probe"',
    ),
    ("coordinator_core.ops.plan_gated_criteria_met", 'registers "plan.gated_criteria_met"'),
    ("coordinator_core.ops.queue_append", 'registers "queue.append"'),
    ("coordinator_core.ops.decision_record_mint",
     'registers "decision_record.mint_id" + "decision_record.release_id"'),
    ("coordinator_core.ops.peer_notice_send", 'registers "peer_notice.send"'),
    ("coordinator_core.ops.peer_notice_check", 'registers "peer_notice.check"'),
    ("coordinator_core.ops.queue_promote", 'registers "queue.promote"'),
    ("coordinator_core.ops.queue_cluster", 'registers "queue.cluster"'),
    ("coordinator_core.ops.queue_scaffold_baton", 'registers "handoff.scaffold_from_queue"'),
    ("coordinator_core.ops.updatedocs_gates", 'registers "updatedocs.gates"'),
    ("coordinator_core.ops.updatedocs_sweeps", 'registers "updatedocs.sweeps"'),
    ("coordinator_core.ops.fleet.memo_list", 'registers "memo.list"'),
    ("coordinator_core.ops.fleet.memo_list_outbox", 'registers "memo.list_outbox"'),
    ("coordinator_core.ops.fleet.memo_check_addressee", 'registers "memo.check_addressee"'),
    ("coordinator_core.ops.fleet.memo_draft", 'registers "memo.draft" (C7 wiring)'),
    ("coordinator_core.ops.fleet.memo_compose", 'registers "memo.compose" (C7 wiring)'),
    ("coordinator_core.ops.fleet.memo_send", 'registers "memo.send" (rebuilt 2026-08-25, C2)'),
    ("coordinator_core.ops.fleet.memo_reconcile_outbox", 'registers "memo.reconcile_outbox"'),
    ("coordinator_core.ops.fleet.memo_sweep_ref_only", 'registers "memo.sweep_ref_only"'),
    ("coordinator_core.ops.fleet.memo_redeliver", 'registers "memo.redeliver"'),
    ("coordinator_core.ops.fleet.memo_blitz_buckets", 'registers "memo.blitz_buckets"'),
    ("coordinator_core.ops.push_outstanding", 'registers "push.outstanding"'),
    ("coordinator_core.ops.deliverable_rollup", 'registers "deliverable.rollup"'),
    ("coordinator_core.ops.research_targets", 'registers "research.targets"'),
    ("coordinator_core.ops.delegation_check", 'registers "delegation.check"'),
    (
        "coordinator_core.ops.spec_backlink_resolve",
        'registers "spec_backlink.resolve", "spec_backlink.rewrite"',
    ),
    (
        "coordinator_core.ops.sizing_decline",
        'registers "sizing.decline" (2026-08-10, single-target applier for the sizing-object '
        '`declined` terminal status)',
    ),
    (
        "coordinator_core.ops.sizing_supersede",
        'registers "sizing.supersede" (2026-10-13, routed -> superseded plus superseded_note '
        'for a refused or replaced run)',
    ),
    (
        "coordinator_core.ops.sizing_ship",
        'registers "sizing.ship" (2026-08-13, single-target applier for the sizing-object '
        '`shipped` terminal status when no plan was ever minted for the routed work)',
    ),
    (
        "coordinator_core.ops.provenance_verify",
        'registers "provenance.verify" (2026-12-11, rebuilds a derived artifact from its pinned '
        'inputs and writes the reproduction receipt the commit gates read)',
    ),
    (
        "coordinator_core.ops.sizing_intake",
        'registers "sizing.intake_mint" (2026-10-14, mints the EM intake sizing seeded with '
        'the newest PM turn and an optional em_brief)',
    ),
    (
        "coordinator_core.ops.sizing_mark_routed",
        'registers "sizing.mark_routed" (2026-10-08, sized -> routed plus goal_id for '
        'cascade-only routes that sizing.ship refuses)',
    ),
    (
        "coordinator_core.ops.sizing_discharge_surfaced",
        'registers "sizing.discharge_surfaced" (2026-09-11, records a PM answer to a '
        '`surfaced_to_pm` item in `pm_resolution` against the artifact that settled it, '
        'leaving the surfaced entry listed)',
    ),
    (
        "coordinator_core.ops.sizing_accept_exit_criterion",
        'registers "sizing.accept_exit_criterion" (2026-09-27, single-target applier for '
        'the sizing-object `exit_criterion.accepted` field — the PM\'s verbatim acceptance '
        'of the primary success / exit criterion at the sizing touchpoint)',
    ),
    (
        "coordinator_core.ops.sizing_accept_unanchored_addition",
        'registers "sizing.accept_unanchored_addition" (2026-12-11, records an EM accept '
        'of an intent clause that traces to no PM, relayed or EM row)',
    ),
    (
        "coordinator_core.ops.sizing_record_xl_exit",
        'registers "sizing.record_xl_exit" (2026-10-03, records the PM\'s XL exit pick '
        'and verbatim quote on a sizing)',
    ),
    (
        "coordinator_core.ops.sizing_record_pm_resolution",
        'registers "sizing.record_pm_resolution" (2026-10-05, records a PM ruling\'s '
        'verbatim quote under an arbitrary `pm_resolution` key on a sizing)',
    ),
    (
        "coordinator_core.ops.sizing_record_register",
        'registers "sizing.record_register" (2026-10-09, writes a sizing\'s '
        '`requirement_register` block with a recomputed rollup)',
    ),
    (
        "coordinator_core.ops.sizing_resize",
        'registers "sizing.resize" (2026-10-01, writes `estimate.tshirt` and the '
        'engine-resolved `route` back to a sizing)',
    ),
    (
        "coordinator_core.ops.sizing_spike_verdict",
        'registers "sizing.record_spike_verdict" (2026-08-14, single-target applier for '
        'the sizing-object `premise.spike_verdict` pointer — the missing producer for the '
        '`plan⇄spike` back-edge\'s trampoline gate)',
    ),
    (
        "coordinator_core.ops.cascade_backstop_sweep",
        'registers "deliverable.cascade_backstop_sweep" (C6c read-only backstop sweep, AC6d)',
    ),
    (
        "coordinator_core.ops.cascade_divergence_report",
        'registers "deliverable.cascade_divergence_report" (single-pass, read-only, '
        "zero-spawn report naming a live record whose engine terminal an implemented "
        "plan already owns, docs/plans/2026-09-23-cascade-write-provenance.md C2)",
    ),
    (
        "coordinator_core.ops.commit_join_divergence_report",
        'registers "commit_ledger.join_divergence_report" (read-only, one-git-spawn report of '
        "ledger vs Deliverable-Id join divergence; never gates)",
    ),
    (
        "coordinator_core.ops.audit_two_repo_rate",
        'registers "goal.kr2_two_repo_rate" (read-only KR2 engine-tool commit count, '
        "pairing leg unmeasured, docs/plans/2026-07-20-kr-baselining-package.md C1)",
    ),
    (
        "coordinator_core.ops.atlas_mechanical_report",
        'registers "update_docs.atlas_mechanical_report" (writes the atlas-mechanical-layer '
        "report via mechanical_report.produce; replies path and counts)",
    ),
    (
        "coordinator_core.ops.cascade_retract",
        'registers "deliverable.cascade_retract" (C6d retraction/revision, AC6f)',
    ),
    (
        "coordinator_core.ops.deliverable_fork_detect",
        'registers "deliverable.fork_detect" (C7 report-only slug-prefix fork-family '
        "detector, AC12 — reachable by name, from no boot/commit-path trigger)",
    ),
    (
        "coordinator_core.ops.ceremony.post_commit_tail",
        "no reachable op; imported for its in-process helpers only",
    ),
    ("coordinator_core.session_ledger.aggregate_chain_loe", 'registers "session_ledger.aggregate_chain_loe"'),
    ("coordinator_core.ops.records_query", 'registers "records.query"'),
    ("coordinator_core.ops.dag_ever_tracked_index", 'registers "dag.rebuild_ever_tracked_index"'),
    (
        "coordinator_core.ops.record_history",
        # KILLED (max 2062ms against the 2000ms bar); its sole caller was the CLI
        # trampoline `coordinator/bin/query-record-history.py`, which now surfaces
        # the refusal. Nothing this module declares dispatches.
        # overengineering-reviewer (finding #1, major) asked this row
        # struck entirely rather than re-annotated. Left in place: the module
        # still declares `@register_op("records.history")`
        # (coordinator_core/ops/record_history.py:657), and
        # test_eager_op_modules_covers_every_register_op.py requires every
        # such module to be _EAGER_OP_MODULES-reachable or it ships
        # present-but-dead (registry MISS at dispatch). That test is the
        # arbiter per this dispatch's brief — striking this row is correct
        # only once the module's `@register_op` decorator (or the module
        # itself) is also removed, which is outside this integration pass.
        "no reachable op; `records.history` was killed under the budget",
    ),
    (
        "coordinator_core.ops.read_sizing_object_fields",
        'registers "sizing.read_object_fields" -- shipped PRESENT-BUT-DEAD: '
        "decorated and listed in `_registry_map.py`, but absent here, so "
        "`import coordinator_core.ops` never registered it and "
        "`coordinator-invoke sizing.read_object_fields` could not resolve it. "
        "Its own suite asserted registry membership and stayed GREEN "
        "throughout, because that test file imports the module directly and "
        "the decorator fires as an import side effect -- a guard or test that "
        "imports what it audits cannot observe declared-but-unreachable. "
        "Caught 2026-08-21 by `test_registry_fast_path_matches_live_registry`, "
        "not by the op's own tests.",
    ),
    (
        "coordinator_core.p4.register",
        'registers "p4.register_workspace" (C7). Lives under coordinator_core/p4/, '
        "not coordinator_core/ops/ — a module outside this package is reachable "
        "for DISPATCH through OP_MODULE_MAP's targeted import, which is why the "
        "op resolves, but reachability for the registry-miss path and "
        "for every census enumerator comes from THIS list alone. Same shape as "
        "`sizing.read_object_fields` above: the p4 suites stayed green because "
        "they import the module directly.",
    ),
    (
        "coordinator_core.p4.session_state",
        'registers "p4.session_state" (C7, D9 S3) — see the sibling p4.register '
        "row above for why an out-of-package op module still needs this entry.",
    ),
    (
        "coordinator_core.ops.handoff_columns_query",
        'registers "handoff.columns" (2026-08-11 pull-surface-four-columns C3 — '
        "batch-computed status/deployment_state/predecessor/shipped_in over live "
        "plus opt-in archived handoffs)",
    ),
    (
        "coordinator_core.ops.cockpit_sections_query",
        'registers "sizings.summary", "workflow_runs.list" (cockpit contract entity asks C9)',
    ),
    (
        "coordinator_core.ops.changelog_ops",
        'registers "changelog.append_day", "changelog.backfill_gaps", '
        '"changelog.compute_day_fields", "changelog.upsert_reviewed" (strang-10 A, DR-216)',
    ),
    ("coordinator_core.ops.cruft_sweep", ""),
    (
        "coordinator_core.ops.completion_ops",
        'registers "plan.append_session" (strang-10 B, DR-216)',
    ),
    (
        "coordinator_core.ops.release_index",
        'registers "release.write_index" (DR-216)',
    ),
    (
        "coordinator_core.ops.review_freeze_diff",
        'registers "review.freeze_diff" (cross-repo/inbox/2026-07-23-claude-central-em-'
        "review-diff-freeze-op-wanted.md)",
    ),
    ("coordinator_core.ops.review_partition_slices", 'registers "review.partition_slices"'),
    ("coordinator_core.ops.review_prep", 'registers "review.prep"'),
    ("coordinator_core.ops.review_reverify", 'registers "review.reverify"'),
    ("coordinator_core.ops.review_reachability", 'registers "review.reachability" (2026-10-08, wired-up gate entry-point and click-path reachability)'),
    (
        "coordinator_core.ops.fleet.backfill_memo_disposition",
        'registers "fleet.backfill_dispositionless_memos"',
    ),
    ("coordinator_core.ops.backfill_reference_edges", 'registers "fleet.backfill_reference_edges"'),
    ("coordinator_core.ops.fleet.reap_unintegrated_findings", 'registers "fleet.reap_unintegrated_findings"'),
    ("coordinator_core.ops.fleet.reap_integrated_findings", 'registers "fleet.reap_integrated_findings"'),
    (
        "coordinator_core.ops.session.reap",
        'registers "session.reap", "session.audit_unreapable"',
    ),
    ("coordinator_core.ops.session.guard_settings_integrity", 'registers "session.guard_settings_integrity"'),
    ("coordinator_core.ops.session.poll_share", 'registers "session.poll_share"'),
    ("coordinator_core.ops.session.record_pickup", 'registers "session.record_pickup"'),
    ("coordinator_core.ops.session.scope_report", 'registers "session.scope_report"'),
    ("coordinator_core.ops.session.safe_commit_offer", 'registers "session.safe_commit_offer"'),
    ("coordinator_core.ops.session_resolve_address", 'registers "session.resolve_address"'),
    ("coordinator_core.ops.session_whoami_live", 'registers "session.whoami_live"'),
    ("coordinator_core.ops.session_peer_roster", 'registers "session.peer_roster"'),
    ("coordinator_core.ops.addressing_suggest", 'registers "addressing.suggest"'),
    ("coordinator_core.ops.codex_runner", 'registers "codex_runner.start", "codex_runner.result"'),
    ("coordinator_core.ops.agent_pipe", 'registers "agent_pipe.start", "agent_pipe.send", "agent_pipe.list_live"'),
    ("coordinator_core.ops.apm_consult", 'registers "apm.consult"'),
    ("coordinator_core.ops.group_em_enter", 'registers "groupem.enter"'),
    ("coordinator_core.ops.group_em_stamp", 'registers "groupem.stamp"'),
    ("coordinator_core.ops.group_em_resolve_addressee", 'registers "groupem.resolve_addressee"'),
    ("coordinator_core.ops.group_em_idle_report", 'registers "groupem.idle_report"'),
    ("coordinator_core.ops.group_em_roll_call", 'registers "groupem.roll_call", "groupem.roll_call_reply", "groupem.roll_call_status"'),
    ("coordinator_core.ops.group_em_roll_call_document", 'registers "groupem.roll_call_document"'),
    ("coordinator_core.ops.group_em_roll_call_start", 'registers "groupem.roll_call_start"'),
    ("coordinator_core.ops.group_em_standing", 'registers "groupem.standing"'),
    ("coordinator_core.ops.group_em_box_hold", 'registers "groupem.box_hold"'),
    ("coordinator_core.ops.group_em_goal_board_refresh", 'registers "groupem.goal_board_refresh"'),
    ("coordinator_core.ops.group_em_admission_post", 'registers "groupem.admission_post"'),
    ("coordinator_core.ops.group_em_admission_spool_read", 'registers "groupem.admission_spool_read"'),
    ("coordinator_core.ops.group_em_slot_grant", 'registers "groupem.slot_grant", "groupem.slot_check"'),
    ("coordinator_core.ops.runs_withheld_overlap", 'registers "runs.withheld_overlap"'),
    ("coordinator_core.ops.ue_headless_test_leg", 'registers "verify.ue_headless_test_leg"'),
    ("coordinator_core.ops.group_em_box_federation", 'registers "groupem.box_register", "groupem.box_place", "groupem.box_send", "groupem.box_roster"'),
    ("coordinator_core.ops.group_em_fleet_capacity", 'registers "groupem.fleet_capacity", "groupem.capacity_admit", "groupem.capacity_place", "groupem.idle_capacity_watch", "groupem.job_progress"'),
    ("coordinator_core.ops.group_em_job_ledger", 'registers "groupem.job_ledger", "groupem.job_ledger_local"'),
    ("coordinator_core.ops.group_em_capacity_release", 'registers "groupem.capacity_release"'),
    ("coordinator_core.ops.group_em_fleet_book", 'registers "groupem.fleet_book"'),
    ("coordinator_core.ops.group_em_capacity_local", 'registers "groupem.capacity_local", "groupem.file_cache_report", "groupem.file_cache_trim"'),
    ("coordinator_core.ops.repo_declared_project_type", 'registers "repo.declared_project_type"'),
    ("coordinator_core.ops.watcher_stand_down", 'registers "workstream_complete.stand_down_watchers"'),
    ("coordinator_core.ops.session_work_state", 'registers "session.work_state"'),
    ("coordinator_core.ops.session_artifact_owner", 'registers "session.artifact_owner"'),
    ("coordinator_core.ops.session_incident_claim", 'registers "session.incident_claim", "session.incident_peers"'),
    ("coordinator_core.ops.handoff_author_fork", 'registers "handoff.author_fork"'),
    ("coordinator_core.ops.handoff_lineage_ancestry", 'registers "handoff.lineage_ancestry"'),
    ("coordinator_core.ops.plan_tasks_mutate", ""),
    ("coordinator_core.ops.criterion_evidence", 'registers "criterion_evidence.record"'),
    ("coordinator_core.ops.rea_ledger_write", 'registers "rea_ledger.write"'),
    ("coordinator_core.ops.plan_narrow_criterion", 'registers "plan.narrow_criterion"'),
    ("coordinator_core.ops.plan_merge", 'registers "plan.merge"'),
    ("coordinator_core.ops.plan_tasks_grouping_digest", 'registers "plan.tasks.grouping_digest"'),
    ("coordinator_core.ops.apm_consult", 'registers "apm.consult"'),
    ("coordinator_core.ops.plan_signoff", 'registers "plan.signoff"'),
    ("coordinator_core.ops.signoff_digest", 'registers "signoff.digest"'),
    (
        "coordinator_core.ops.plan_tasks_spine_drift_check",
        'registers "plan.tasks.spine_drift_check" (read-only spine-vs-tree drift '
        "check, reusing close_out_and_stamp's commit-coverage oracle)",
    ),
    ("coordinator_core.ops.engine_drift", 'registers "engine.drift"'),
    (
        "coordinator_core.ops.engine_registration_completeness",
        'registers "engine.registration_completeness"',
    ),
    ("coordinator_core.plugin_health.drift", 'registers "plugin_health.drift"'),
    ("coordinator_core.plugin_health.scan", 'registers "plugin_health.scan"'),
    ("coordinator_core.plugin_health.sentinel", 'registers "plugin_health.sentinel"'),
    ("coordinator_core.plugin_health.forwarder_drift", 'registers "plugin_health.forwarder_drift"'),
    ("coordinator_core.ops.cartography_tree", 'registers "cartography.tree"'),
    ("coordinator_core.ops.cartography_file_index", 'registers "cartography.file_index"'),
    ("coordinator_core.ops.cartography_symbols", 'registers "cartography.symbols"'),
    ("coordinator_core.ops.cartography_edges", 'registers "cartography.edges", "cartography.count_references"'),
    ("coordinator_core.ops.cartography_op_edges", 'registers "cartography.op_edges"'),
    ("coordinator_core.ops.docindex_emit", 'registers "docindex.emit"'),
    ("coordinator_core.ops.memo_triage", 'registers "memo.triage"'),
    ("coordinator_core.ops.distill_scope", 'registers "distill.scope"'),
    ("coordinator_core.ops.backlog_triage_pass", 'registers "backlog.triage_pass"'),
    ("coordinator_core.ops.distill_workflow_input", 'registers "distill.workflow_input"'),
    ("coordinator_core.ops.distill_launch_args", 'registers "distill.launch_args"'),
    ("coordinator_core.ops.workflow_validate", 'registers "workflow.validate"'),
    ("coordinator_core.ops.workflow_scaffold", 'registers "workflow.scaffold"'),
    ("coordinator_core.ops.workflow_bind", 'registers "workflow.bind_args"'),
    ("coordinator_core.ops.compute_layer_scaffold.op", 'registers "compute_layer.scaffold"'),
    ("coordinator_core.ops.dispatch_emit.op", 'registers "dispatch.emit"'),
    ("coordinator_core.ops.dispatch_test_leg", 'registers "dispatch.test_leg"'),
    ("coordinator_core.ops.engine_ask_submit", 'registers "engine_ask.submit"'),
    ("coordinator_core.ops.bug_blitz_submit", 'registers "bug_blitz.submit"'),
    (
        "coordinator_core.ops.workflow_fire.op",
        'registers "workflow.fire", "workflow.fire_status"',
    ),
    (
        "coordinator_core.ops.workflow_fire.wait",
        'registers "workflow.fire_wait", "headless.execute"',
    ),
    ("coordinator_core.ops.workflow_fire.session_runs_op", 'registers "workflow.session_runs"'),
    ("coordinator_core.ops.dispatch_emit.backfill_run_records", 'registers "dispatch.backfill_run_records"'),
    ("coordinator_core.ops.dispatch_emit.cli_write_claim", 'registers "dispatch.claim_cli_write"'),
    ("coordinator_core.ops.research_promote_out", 'registers "research.promote_out"'),
    (
        "coordinator_core.ops.review_stamp",
        'registers "review_stamp.mint", "review_stamp.check"',
    ),
    (
        "coordinator_core.ops.review_mint.wave_bookkeeping",
        'registers "review_mint.bookkeep_wave"',
    ),
    (
        "coordinator_core.ops.review_mint.supersede",
        'registers "review_mint.record_superseding_review"',
    ),
    ("coordinator_core.ops.verdict_record_op", 'registers "test_verdict.record"'),
    ("coordinator_core.ops.suite_runs_op", 'registers "testing.suite_runs"'),
    (
        "coordinator_core.ops.test_leg_remote",
        'registers "test_leg.remote_run", "test_leg.remote_poll", "agent_leg.remote_run", "agent_leg.remote_poll"',
    ),
    ("coordinator_core.completion_receipts.approve", 'registers "receipt.approve"'),
    ("coordinator_core.ops.strategic_generate", 'registers "strategic.generate"'),
    ("coordinator_core.ops.strategic_emit", 'registers "strategic.emit"'),
    ("coordinator_core.ops.handoff_close_origin_stub", 'registers "handoff.close_origin_stub"'),
    ("coordinator_core.ops.session_hierarchy_derive", 'registers "session_hierarchy.derive"'),
    ("coordinator_core.goals.reassess_krs", ""),
    ("coordinator_core.ops.deferral_detect_orphan_memo", 'registers "deferral.detect_orphan_memo"'),
    ("coordinator_core.ops.deferral_detect_partial_strangle", 'registers "deferral.detect_partial_strangle"'),
    ("coordinator_core.ops.fleet.archive_release_accumulator", 'registers "fleet.archive_release_accumulator"'),
    ("coordinator_core.ops.fleet.archive_paper_trail", 'registers "fleet.archive_paper_trail"'),
    ("coordinator_core.ops.fleet.archive_queue_entry", 'registers "fleet.archive_queue_entry"'),
    ("coordinator_core.ops.fleet.migrate_handoff_vocabulary", 'registers "fleet.migrate_handoff_vocabulary"'),
    ("coordinator_core.ops.fleet.migrate_prose_queue", 'registers "fleet.migrate_prose_queue"'),
    ("coordinator_core.ops.fleet.archive_sizings", 'registers "fleet.archive_terminal_sizings"'),
    ("coordinator_core.ops.fleet.klabauter_freshness", 'registers "fleet.klabauter_freshness"'),
    ("coordinator_core.ops.fleet.authoring_checkout_freshness", 'registers "fleet.authoring_checkout_freshness"'),
    (
        "coordinator_core.ops.orphan_branch_sweep",
        'registers "git_branch.compute_descendant_tip", "git_branch.detect_unpushed_commits", '
        '"git_branch.list_unmerged_work", "git_branch.verify_commit_in_review_window"',
    ),
    ("coordinator_core.ops.bootstrap_repo", 'registers "repo_setup.validate_target_root"'),
    ("coordinator_core.ops.ensure_python3_exe_shim", 'registers "install.detect_python3_appx_stub"'),
    ("coordinator_core.ops.content_root_resolve", 'registers "install.content_root_resolve"'),
    ("coordinator_core.ops.codex_worker_root_readback", 'registers "codex.worker_root_readback"'),
    ("coordinator_core.ops.draft_plan_aging", 'registers "plan.list_stale_executing", "plan.list_orphaned"'),
    ("coordinator_core.ops.plan_suggest_completion_steps", 'registers "plan.suggest_completion_steps"'),
    ("coordinator_core.ops.ceremony.chunk_commits", 'registers "ceremony.chunk_commits"'),
    ("coordinator_core.ops.session_commits", 'registers "session.commits"'),
    ("coordinator_core.ops.session_baton_mint", 'registers "session_baton.mint"'),
    ("coordinator_core.ops.session_baton_promote", 'registers "session_baton.promote"'),
    ("coordinator_core.ops.session_landing_hold", 'registers "session.landing_hold"'),
    ("coordinator_core.ops.handoff_human_gate_clear", 'registers "handoff.human_gate_clear"'),
    ("coordinator_core.ops.baton_pm_turns", 'registers "baton.pm_turn_append", "baton.pm_turns"'),
    ("coordinator_core.ops.pm_directive_map", 'registers "baton.pm_directive_unmapped", "baton.pm_directive_dispose", "hooks.sessionend_pm_directive_check"'),
    ("coordinator_core.ops.self_persist_findings", 'registers "findings.self_persist_fallback"'),
    ("coordinator_core.ops.workday_stitch_sidecar_summary", 'registers "workday.stitch_sidecar_into_summary"'),
    ("coordinator_core.ops.write_identity_file", 'registers "install.write_identity_file"'),
    ("coordinator_core.install.clone_sibling_repo", 'registers "install.clone_idempotent"'),
    (
        "coordinator_core.install.prereq_probe",
        'registers "install.probe_skill_frontmatter_valid", "install.probe_windows_terminal_presence"',
    ),
    ("coordinator_core.install.shell_rc_guard", 'registers "install.write_shell_rc_guard_block"'),
    ("coordinator_core.install.wrapper_onto_path", 'registers "install.wrapper_onto_path"'),
    (
        "coordinator_core.ops.assert_doctrine_cross_reference_counts",
        'registers "doctrine.assert_cross_reference_counts"',
    ),
    ("coordinator_core.ops.cartography_stack", 'registers "cartography.stack"'),
    ("coordinator_core.ops.cartography_chunk_table", 'registers "cartography.chunk_table"'),
    ("coordinator_core.ops.ceremony.snapshot_diff_and_head", 'registers "review.snapshot_diff_and_head"'),
    (
        "coordinator_core.ops.detect_changed_dependency_manifests",
        'registers "dependency.detect_changed_manifests"',
    ),
    ("coordinator_core.ops.detect_plugin_layout", 'registers "detect.plugin_layout"'),
    ("coordinator_core.ops.detect_primary_languages", 'registers "detect.primary_languages"'),
    ("coordinator_core.ops.init_anchor_injection_state", 'registers "ceremony.init_anchor_injection_state"'),
    (
        "coordinator_core.ops.lessons_filter",
        'registers "lessons.filter_undated_universal", "lessons.reject_orphan_strip_entries"',
    ),
    ("coordinator_core.ops.list_files_newer_than_marker", 'registers "percolate.list_files_newer_than_marker"'),
    ("coordinator_core.ops.merge_quiet_activity_gate", 'registers "merge.quiet_activity_gate"'),
    (
        "coordinator_core.ops.parse_cli_args",
        'registers "cli.parse_flag", "cli.parse_date_flags"',
    ),
    ("coordinator_core.ops.probe_fresh_repo_noop", 'registers "update_docs.probe_fresh_repo_noop"'),
    (
        "coordinator_core.ops.release_tagging",
        'registers "release.cut_tag", "release.cut_tag_and_publish"',
    ),
    ("coordinator_core.ops.repo_bootstrap", 'registers "repo.clone_and_register"'),
    ("coordinator_core.ops.repo_induct.handler", 'registers "repo.induct"'),
    ("coordinator_core.ops.sibling_repo_provision", 'registers "repo.provision_local"'),
    ("coordinator_core.ops.resolve_mcp_server_cli_path", 'registers "mcp.resolve_server_cli_path"'),
    ("coordinator_core.ops.resolve_swept_baton", 'registers "baton.resolve_swept_in_archive"'),
    ("coordinator_core.ops.run_pip_audit", 'registers "ci.run_pip_audit"'),
    ("coordinator_core.ops.run_semgrep_scan", 'registers "ci.run_semgrep_scan"'),
    ("coordinator_core.ops.run_shellcheck_sweep", 'registers "ci.run_shellcheck_sweep"'),
    ("coordinator_core.ops.run_commenting_sweep", 'registers "ci.run_commenting_sweep"'),
    ("coordinator_core.ops.campaign_enumerate", 'registers "records.by_origin_plan"'),
    (
        "coordinator_core.ops.verify_scout_inventory_completeness",
        'registers "research.verify_scout_inventory_completeness"',
    ),
    ("coordinator_core.ops.research_archive_workdir", 'registers "research.archive_workdir"'),
    ("coordinator_core.ops.research_close", 'registers "research.close"'),
    ("coordinator_core.ops.research_rerun_emit_op", 'registers "research.rerun_emit"'),
    ("coordinator_core.ops.research_reground", 'registers "research.reground"'),
    ("coordinator_core.ops.research_shape", 'registers "research.shape"'),
    ("coordinator_core.ops.requirement_register_stall", 'registers "requirement_register.stall_report"'),
    (
        "coordinator_core.ops.research_dir_restructure",
        'registers "research.restructure_for_repeat_topic"',
    ),
    (
        "coordinator_core.ops.session.rotate_orphan_sweep_log",
        'registers "session.rotate_orphan_sweep_log"',
    ),
    ("coordinator_core.ops.create_github_remote", 'registers "repo.create_and_push_remote"'),
    (
        "coordinator_core.ops.merge_branch_into_workstream",
        'registers "branch.merge_into_workstream"',
    ),
    ("coordinator_core.ops.push_restore_dirt_aside", 'registers "push.restore_dirt_aside"'),
    (
        "coordinator_core.ops.copy_plugin_template",
        'registers "repo_setup.copy_console_subprocess_tripwire"',
    ),
    (
        "coordinator_core.ops.workday_surface_auto_push_failure_stats",
        'registers "workday.surface_auto_push_failure_stats"',
    ),
    (
        "coordinator_core.ops.push_failure_verdict",
        'registers "git.push_failure_verdict"',
    ),
    (
        "coordinator_core.ops.verify_fix_files_changed",
        'registers "bug_sweep.verify_fix_files_changed"',
    ),
    ("coordinator_core.ops.hibernate_machine", 'registers "machine.hibernate"'),
    ("coordinator_core.ops.run_pre_ci_hooks", 'registers "percolate.run_pre_ci_hooks"'),
    ("coordinator_core.ops.scan_content_leakage", 'registers "percolate.scan_content_leakage_tiers"'),
    (
        "coordinator_core.ops.session.resolve_chain_terminal_disposition",
        'registers "session.resolve_chain_terminal_disposition"',
    ),
    ("coordinator_core.ops.resolve_baton_path", 'registers "baton.resolve_path_and_repo"'),
    ("coordinator_core.ops.baton_carry_forward", 'registers "baton.carry_forward", "baton.carry_forward_read"'),
    ("coordinator_core.ops.baton_close_report", 'registers "baton.close_report"'),
    ("coordinator_core.ops.baton_close_commit", 'registers "baton.close_commit"'),
    ("coordinator_core.ops.baton_bulk_set", 'registers "baton.bulk_set"'),
    ("coordinator_core.ops.poll_scratch_dir", 'registers "fanout.poll_scratch_dir"'),
    (
        "coordinator_core.ops.fanout.ops",
        'registers "fanout.compose", "fanout.census", "fanout.reconcile"',
    ),
    ("coordinator_core.ops.scratchpad_sweep", 'registers "scratchpad.sweep"'),
    ("coordinator_core.ops.scratch_delete", 'registers "scratch.delete"'),
    ("coordinator_core.ops.ask_spool_withdraw", 'registers "ask_spool.withdraw"'),
    ("coordinator_core.ops.reconcile_bind_conflict_paths", 'registers "reconcile.bind_conflict_paths"'),
    ("coordinator_core.ops.run_hold_op", 'registers "run.hold"'),
    ("coordinator_core.ops.false_finished_sweep", 'registers "run.false_finished_sweep"'),
    ("coordinator_core.ops.external_workspace_rehydrate", 'registers "external_workspace.rehydrate"'),
    ("coordinator_core.ops.scratch_record", 'registers "scratch.record_run_path", "scratch.keep"'),
    ("coordinator_core.ops.sidecar_write", 'registers "sidecar.write"'),
    ("coordinator_core.ops.run_paths_trash", 'registers "run.paths_trash"'),
    ("coordinator_core.ops.worker_cleanup", 'registers "scratch.remove", "proc.stop_own_child"'),
    ("coordinator_core.ops.memo_fate_partition", 'registers "memo.fate_partition"'),
    ("coordinator_core.ops.memo_fate_backfill", 'registers "memo.fate_backfill"'),
    ("coordinator_core.ops.distill_curation_status", 'registers "distill.curation_status"'),
    (
        "coordinator_core.ops.distill_disposal_manifest",
        'registers "distill.assemble_disposal_manifest"',
    ),
    ("coordinator_core.ops.distill_stamp_disposal", 'registers "distill.stamp_disposal"'),
    ("coordinator_core.ops.distill_write_curated_clusters", 'registers "distill.write_curated_clusters"'),
    ("coordinator_core.ops.distill_apply_disposal", 'registers "distill.apply_disposal"'),
    ("coordinator_core.ops.warp_consumed_cleanup", 'registers "warp.consumed_cleanup"'),
    ("coordinator_core.ops.distill_bookkeeping", 'registers "distill.bookkeeping"'),
    ("coordinator_core.ops.crossrepo_closure_status", 'registers "crossrepo.closure_status"'),
    ("coordinator_core.ops.ceremony.update_docs_worklist", 'registers "ceremony.update_docs_worklist"'),
    ("coordinator_core.ops.ceremony.update_docs_bookkeeping", 'registers "ceremony.update_docs_bookkeeping"'),
    ("coordinator_core.ops.ceremony.plan_wiki_map", 'registers "ceremony.plan_wiki_map"'),
    ("coordinator_core.ops.ceremony.wiki_candidates", 'registers "ceremony.wiki_candidates"'),
    ("coordinator_core.ops.post_run_finish", 'registers "post_run.finish"'),
    (
        "coordinator_core.ops.tracker.advance_status",
        'registers "tracker.advance_status" (provisional — see module docstring\'s '
        '"Provisional classification" section: no ratified DR carve-out yet)',
    ),
    (
        "coordinator_core.ops.tracker.fold_observed_set",
        'registers "tracker.fold_observed_set" (sat-01b C5, DR-241-affirmed; '
        "no longer actuated from session.boot_sweep as of the C3/C5 boot-backstop "
        "rebuild, docs/plans/2026-08-22-the-boot-backstop-asks-git-nothing.md — "
        "relocated to a ceremony-gate call site (coordinator-claude side, per "
        "C3's cross-repo-memo wiring), opt-in-by-existence only)",
    ),
    (
        "coordinator_core.ops.tracker.mint_person",
        'registers "tracker.mint_person" (sat-06 C4, DR-241-affirmed producer-'
        "facing op that mints a person through the sovereign-tracker person "
        "registry, per-repo, no cross-tree write)",
    ),
    (
        "coordinator_core.ops.tracker.assign",
        'registers "tracker.assign" (the first production caller of the '
        "item_person edge — writes/retracts through tracker_entities' "
        "existing emit_item_person_added/emit_item_person_retracted, "
        "per-repo, no cross-tree write)",
    ),
    (
        "coordinator_core.ops.tracker.render_status",
        'registers "tracker.render_status" (sat-06 C3 — the read-only status '
        "projection, classified MUTATING by DR-241's 2026-08-20 amendment as "
        "conservative-by-construction rather than descriptive)",
    ),
    (
        "coordinator_core.ops.tracker.completion_policy",
        'registers "tracker.assert_code_complete" (C11 — DR-318 D2\'s routed '
        "op surface for sat-04's tracker_completion_policy; wraps "
        "emit_code_complete_assert, a real write via tracker_transitions."
        "emit_transition, classified MUTATING on the merits)",
    ),
    (
        "coordinator_core.ops.tracker.push_suggestion",
        'registers "tracker.push_suggestion" (sat-06 C4 — the producer-'
        "facing write op: resolves ownership via tracker_holder."
        "write_root_for, then routes a local write through the store's own "
        "append entrypoint "
        "vs a DR-338 delivery envelope committed into a peer repo's "
        "cross-repo/inbox/, never a direct cross-tree open())",
    ),
    (
        "coordinator_core.ops.tracker.fold_ownership",
        'registers "tracker.fold_ownership" (a read op answering who owns/is '
        "assigned one item — folds item_person retractions and person_merged "
        "resolution via tracker_projection, classified MUTATING per DR-241's "
        "2026-08-20 conservative-by-construction amendment)",
    ),
    ("coordinator_core.ops.priority_set", 'registers "priority.set"'),
    ("coordinator_core.ops.priority_drain", 'registers "priority.drain"'),
    ("coordinator_core.ops.distill_curate_clusters", 'registers "distill.curate_clusters"'),
    (
        "coordinator_core.ops.diagnostics_probes",
        'registers "diagnostics.always_succeeds", "diagnostics.always_refuses", '
        '"diagnostics.always_structural_pin" (write-free transport-failure probes)',
    ),
    (
        "coordinator_core.ops.gate_validate_invocable",
        'registers "gate.validate_invocable" (merge-gate DoD checker skeleton, '
        "docs/plans/2026-07-20-merge-gate-dod-engine-enforced.md § C1)",
    ),
    (
        "coordinator_core.ops.gate_liveness.resolve",
        'registers "gate_liveness.resolve" (external_gate closure_key join '
        "reader, docs/plans/2026-08-21-a-discharged-gate-tells-the-row-waiting.md § C1)",
    ),
    (
        "coordinator_core.ops.gate_liveness.reconcile",
        'registers "gate_liveness.reconcile" (dry-run-default, precondition-'
        "checked external_gate cleared: true flip through stamp, "
        "docs/plans/2026-08-21-a-discharged-gate-tells-the-row-waiting.md § C2)",
    ),
    (
        "coordinator_core.ops.cmd_autorun_guard",
        'registers "install.detect_cmd_autorun_coverage", '
        '"install.write_cmd_autorun_guard", "install.strip_cmd_autorun_guard" '
        "(cmd.exe AutoRun coverage-gap probe/write/strip)",
    ),
    (
        "coordinator_core.ops.app_session",
        'registers "app_session.launch", "app_session.census", '
        '"app_session.teardown", "app_session.validate" (docs/plans/2026-08-15-app-session-launch-'
        "census-teardown-ops.md § C3)",
    ),
    (
        "coordinator_core.ops.op_budget_breaches",
        'registers "op_census.breaches" (the budget-breach surface — DR-344-the-'
        "brightline-process-budget-for-agent-klabauter.md)",
    ),
    (
        "coordinator_core.ops.doctor_kept_blobs",
        'registers "doctor.recover_kept_blobs" (re-creates kept.json blobs absent from the object '
        "store; the doctor layer is the report half; explicit-only bulk remediation under the "
        "DR-344 bulk-transfer carve-out, PM-delegated)",
    ),
    (
        "coordinator_core.ops.freshness_commit_delta",
        'registers "freshness.commit_delta" (workday-start doc/test/bug-sweep '
        "commit-delta producer — docs/plans/2026-09-10-cartography-churn-producer-"
        "and-staleness-registrations.md § C3)",
    ),
    (
        "coordinator_core.ops.skill_preconditions",
        'registers "skill.preconditions" (one verdict per precondition check the plugin '
        "skill-preconditions.yaml registers for a skill; read-only, no refresh)",
    ),
    (
        "coordinator_core.ops.code_intel_freshness",
        'registers "code_intel.freshness" (changed-file re-extract and empty-docstring queue)',
    ),
    (
        "coordinator_core.ops.code_intel_workstate_index",
        'registers "code_intel.workstate_index" (symbol/file to plan, DR, lesson and log index)',
    ),
    (
        "coordinator_core.ops.warm_guard_evaluate",
        'registers "warm_guard.evaluate" (the warm-side bash-guard chain — state/'
        "handoffs/2026-08-23-the-warm-guard-op-gets-registered.md)",
    ),
    (
        "coordinator_core.merge_assemble.ops",
        'registers "merge_assemble.apply" (chunk C6, '
        "docs/plans/2026-08-26-merges-directives-stop-starting-interpreters.md). "
        'merge_assemble.brief was DELETED 2026-08-27 (kill ledger K-114) and is '
        "struck from this annotation: the module stays eager for apply, and an "
        "advertised-but-absent op reads to the annotation guard as a name "
        "committed ahead of its op.",
    ),
    (
        "coordinator_core.baton_assemble.ops",
        'registers "baton_assemble.brief", "baton_assemble.apply" — making '
        "baton_assemble reachable through the warm engine (previously served "
        'only via the COLD entry_point_shim "baton-assemble" forwarder).',
    ),
    (
        "coordinator_core.consolidate_assemble.ops",
        'registers "consolidate_assemble.brief" — the read-only '
        "/consolidate-git decision object, classified COMPUTE_ONLY so a warm "
        "timeout on `consolidate-assemble brief` is retry-safe.",
    ),
    (
        "coordinator_core.learn_lessons_pipeline.ops",
        'registers "learn_lessons_pipeline.brief", "learn_lessons_pipeline.apply" '
        "— C5's outbox-drain/age-sweep/run-stamp pipeline; without this entry the "
        "module never imports on the warm-engine path, so OP_CLASSIFICATION/"
        "_OP_KEY_SCOPE/ASSEMBLER_DISPATCHABLE rows for both ops name an op that "
        "never actually registers.",
    ),
    (
        "coordinator_core.ops.grind_ops",
        'registers "lessons.extract", "lessons.verify_extraction", '
        '"doctrine.surface_split_regenerate" (the queue-grind engine\'s closed '
        "source/verify/regenerate op list). Complete on OP_MODULE_MAP/"
        "OP_CLASSIFICATION/_OP_KEY_SCOPE but missed this table at registration "
        "time — caught by test_registration_quad.py's live-tree eager-modules "
        "surface check.",
    ),
    (
        "coordinator_core.ops.warm_request_status",
        'registers "warm.request_status" (docs/plans/2026-09-23-warm-dispatch-'
        "reconcile.md C4 — the poll op named in a -32004 envelope; this leg's "
        "handler runs only on the cold/pool path and always answers "
        "unknowable(no-resident-engine), never not_received; the accept "
        "process's `_serve_line` intercepts and answers it from AckStore instead)",
    ),
]

# module dotted-path -> the exception raised the last time we tried to import
# it. Populated by _eager_import_all() on a per-module ImportError/Exception;
# cleared on a subsequent successful import of that same module (self-healing
# if the module is fixed mid-process, e.g. under pytest --looponfail). Read by
# coordinator_core.ipc's dispatch_message to turn a registry MISS on a
# poisoned module's op into the real cause instead of a generic "Method not
# found" (see ipc.py's METHOD_NOT_FOUND branch).
_POISONED_MODULES: Dict[str, BaseException] = {}


def get_poisoned_modules() -> Dict[str, BaseException]:
    return dict(_POISONED_MODULES)


def _eager_import_all(deadline: "float | None" = None) -> None:
    """Import every production op module, firing each one's register_op(...)
    side-effect. This is the exact set of imports that used to run
    unconditionally at package-init time; it is now also independently
    callable (by ipc.py's registry-miss fallback) to force full registration
    on demand, regardless of which submodules (if any) are already imported.
    (Before 2026-08-22 this also read "regardless of the
    COORDINATOR_CORE_LAZY_OPS flag"; there is no such flag now.)

    Resilient-and-loud (2026-07-21): each module is imported independently.
    A single module's import failure is:
      1. NOT allowed to prevent any other module from registering (resilience).
      2. Printed to stderr immediately, naming the module and the real
         exception (loudness) — never swallowed, never merely debug-logged.
      3. Recorded in _POISONED_MODULES so a later dispatch of one of that
         module's ops can raise the real cause (see coordinator_core.ipc).
    See the module docstring's "Negative-spec" for the try/except-pass
    anti-pattern this deliberately avoids.

    `deadline` (a `time.monotonic()` instant) stops the loop once passed; the modules left
    register on their first targeted per-op import. None imports them all.
    """
    for module_path, _note in _EAGER_OP_MODULES:
        if deadline is not None and _time.monotonic() >= deadline:
            break
        try:
            if module_path == "coordinator_core.hooks":
                hooks_module = importlib.import_module(module_path)
                hooks_module._eager_import_all(deadline=deadline)
                for poisoned_path, poisoned_exc in hooks_module.get_poisoned_modules().items():
                    _POISONED_MODULES[poisoned_path] = poisoned_exc
            else:
                importlib.import_module(module_path)
        except Exception as exc:  # noqa: BLE001 — intentional broad catch, see docstring
            _POISONED_MODULES[module_path] = exc
            # ERROR-severity logging call (§ FUNCTION gate C4C brief "make the
            # silent swallow observable") ALONGSIDE the pre-existing stderr
            # print below — control flow is UNCHANGED (still resilient: no
            # raise, every other module still gets its own import attempt).
            # This is purely about making a per-module import failure land
            # in anything that watches Python's logging machinery (e.g. a
            # log-aggregation handler attached to the root logger), which a
            # bare stderr print to an unread hermetic subprocess (§
            # `coordinator_core/percolate/engine.py` `run_function_gate`,
            # which only inspects stdout for "GATE_OK"/stderr for a
            # "GATE_FAIL:" marker it never emits here) does not reach.
            _logger.error(
                "coordinator_core.ops: FAILED to import %r (%s: %s) — its "
                "op(s) will NOT be registered",
                module_path,
                type(exc).__name__,
                exc,
            )
            print(
                f"coordinator_core.ops: FAILED to import {module_path!r} "
                f"({type(exc).__name__}: {exc}) — its op(s) will NOT be "
                f"registered; the other {len(_EAGER_OP_MODULES) - 1} op "
                f"modules are unaffected. Dispatching any op owned by this "
                f"module will re-raise this exact cause instead of "
                f"'unknown op'.",
                file=_sys.stderr,
            )
            _traceback.print_exc(file=_sys.stderr)
        else:
            _POISONED_MODULES.pop(module_path, None)


# Lazy is the only mode: importing this bare package never eagerly registers
# any op. The former `_lazy_ops_requested()` gate (COORDINATOR_CORE_LAZY_OPS
# env var / sys._coordinator_core_lazy_ops in-process attribute) is retired —
# there is no longer a flag to read or a channel to arm, so no conditional
# call to _eager_import_all() happens here. Callers reach registration
# through the targeted per-op import (ipc.py's registry-miss path) or, for the
# rare full-registration need, by calling _eager_import_all() directly.
