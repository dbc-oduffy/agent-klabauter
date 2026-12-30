"""Accepted params for the remaining op families named n to z."""

from __future__ import annotations

from typing import Dict


def _keys(names: str) -> frozenset[str]:
    return frozenset(names.split())


# queue.append's own params.
_QUEUE_APPEND_NAMED = (
    "body change_kind closed_at closed_by commitment committed_by created created_by_agent "
    "environment evidence from_repo how_to_apply memo observed proposed_action proposed_target "
    "queue_scope repro_steps risk schema scope session_id severity source status surface tags "
    "target_wiki title trigger why why_blocked "
)

# queue.append forwards these to the entry when the row's schema contract declares them; a field
# added to a queue schema must be added here or dispatch refuses it.
_QUEUE_APPEND_SCHEMA_FIELDS = (
    "acceptance_rows apm_recommendation appetite ask_class ask_conflicts autonomous_discharge "
    "awaiting_gate baton blocked_by boundary_in_notch case_against closed_reason "
    "coordinator_root_path declaration declined_note deferred_by deferred_until deliverable_id "
    "deliverables dependency_annotations design_route detent_discharges detents doc_consumers "
    "em_analysis estimate exit_criterion family field fork goal_id goals id initiative initiatives "
    "intent intent_source interaction_mode key_results label mechanically_uniform name note "
    "objective owner parent_goal_id peer_notes period period_value plan pm_approved pm_decision "
    "pm_resolution pm_verbatims precedent premise priority probe promoted_to provenance "
    "requested_at requested_by requirement_register research research_ineligible resolution route "
    "scope_tags scout_evidence sequence session set_at set_by source_repo specs spike_amendments "
    "superseded_note supersedes surfaced_to_pm target_date target_id target_kind tie_break value "
    "weekly_perceptible workstream workstream_id writes xl_exit "
)

PARAMS: Dict[str, frozenset[str]] = {
    "orientation.regenerate_cache": _keys("check invoker pinboard pinboard_set"),
    "p4.register_workspace": _keys(
        "client p4_checkout_tool p4_submit_tool port repo_key repo_root user"
    ),
    "percolate.build_token_index": _keys("root"),
    "percolate.run": _keys(
        "dest_prefix effective_source_count liveness_root phase removed_rels rename_manifest scope source_root "
        "store_path target target_name target_root written_paths"
    ),
    "plugin_health.sentinel": _keys("arg mode"),
    "post_run.finish": _keys(
        "evidence pipeline porcelain result run_id session_id touched wiki_paths"
    ),
    "priority.drain": _keys("set_by"),
    "priority.set": _keys("note priority set_by target_id target_kind timeout"),
    "proc.stop_own_child": _keys("caller_pid caller_session_id pid record root_pid"),
    "provenance.verify": _keys("artifacts range repo_root"),
    "push.outstanding": _keys(
        "allow_protected_branch decide_only protected_branch_override_reason session_id"
    ),
    "push.restore_dirt_aside": _keys("list record"),
    "queue.append": _keys(_QUEUE_APPEND_NAMED + _QUEUE_APPEND_SCHEMA_FIELDS),
    "queue.promote": _keys(
        "body change_kind content_root evidence from_repo scope_tags target_wiki title"
    ),
    "rea_ledger.write": _keys("kind records"),
    "receipt.approve": _keys("approved_by pm_quote pm_quote_ref receipt_id repo_root verdict"),
    "release.cut_tag": _keys("merge_sha repo_root tag_prefix"),
    "release.cut_tag_and_publish": _keys("merge_sha release_notes repo_root tag_prefix"),
    "release.write_index": _keys("repo_root report tag_prefix"),
    "repo.clone_and_register": _keys("clone_url dest_path repo_key"),
    "repo.create_and_push_remote": _keys("name remote repo_root visibility"),
    "repo.provision_local": _keys("assent manifest"),
    "repo_setup.copy_console_subprocess_tripwire": _keys("target_repo_root"),
    "research.archive_workdir": _keys("dry_run repo_root run_id topic"),
    "research.close": _keys(
        "audience permanence code_lookup evidence group_runs halted_segments inconclusive local_root met_by outputs "
        "require_claims require_grounding require_outputs require_segment_outputs rerun_emit run_id "
        "scratch_dir segment_dirs session_id sizing tier topic topic_slug value_class"
    ),
    "research.promote_out": _keys("review_ref run_id session_id"),
    "research.reground": _keys("brief run_id scratch_dir session_id"),
    "research.restructure_for_repeat_topic": _keys(
        "archived_paper_trail_dir dated_result_path topic_slug"
    ),
    "review.freeze_diff": _keys("paths range slice_id worktree"),
    "review.partition_slices": _keys(
        "adopted_paths base head head_fallback path_bases paths roster rostered run_id slice_prefix "
        "worktree"
    ),
    "review.prep": _keys(
        "base bind_run_id committed_only group_count group_index head leg live_runs paths plan_path "
        "regenerate run_id session_id slice_prefix worktree"
    ),
    "review.reverify": _keys(
        "base base_export_path cause_files exact_run_id export_failing_path failing failing_at_base "
        "failing_before failing_output leg_passed plan_path probe revise_notes ruled_foreign run_id "
        "run_key session_id setup_errors sidecars slice_prefix slice_prefixes verdict_context"
    ),
    "review.snapshot_diff_and_head": _keys("base_ref findings_dir head_ref"),
    "review_mint.bookkeep_wave": _keys(
        "plan_id prep_sidecar record_stem repo_root session_id stage_returns wave_sidecar_paths"
    ),
    "review_mint.record_superseding_review": _keys(
        "commit_range deliverable_id from_share judge_result plan prep_sidecar repo_root session_id "
        "stage_returns supersedes wave_sidecar_paths"
    ),
    "review_stamp.mint": _keys("build_test plan repair repo_root superseding_record"),
    "review_stamp.rejudge": _keys("plan repo_root"),
    "run.paths_trash": _keys("chunk_id paths repo_root run_id"),
    "scratch.delete": _keys("chunk_id paths repo_root run_id scratch_root_paths"),
    "scratch.keep": _keys("path purpose repo_root run_id ttl_hours"),
    "scratch.record_run_path": _keys("paths repo_root run_id"),
    "scratch.remove": _keys("paths repo_root"),
    "scratchpad.sweep": _keys(
        "project_slugs reclaim size_cut_floor_days size_cut_large_file_bytes "
        "size_cut_large_file_floor_days size_cut_target_bytes temp_root ttl_days "
        "watchdog_ceiling_secs"
    ),
    "session.guard_settings_integrity": _keys("config_dir"),
    "session.incident_claim": _keys("key note release repo_root"),
    "session.landing_hold": _keys("action session_id"),
    "session.reap": _keys("force repo_root"),
    "session.record_pickup": _keys("deliverable_id handoff_relpath repo_root sid"),
    "session.rotate_orphan_sweep_log": _keys("repo_root"),
    "session.safe_commit_offer": _keys(
        "cwd dry_run groups message on_main_reason run_id run_token script_path session_id"
    ),
    "session_hierarchy.derive": _keys(""),
    "sidecar.write": _keys("content dir name repo_root"),
    "spec_backlink.rewrite": _keys("paths"),
    "strategic.emit": _keys("target_root"),
    "strategic.generate": _keys("prev_snapshot snapshot target_root"),
    "test_leg.remote_run": _keys(
        "budget_s digest files_b64 git_bundle_b64 head_sha patch_b64 targets"
    ),
    "test_verdict.record": _keys("plan repo_root result"),
    "tracker.advance_status": _keys("stub_ids to_status tracker_path"),
    "tracker.assert_code_complete": _keys(
        "actor closure_fidelity item_id reachable_on_default_branch repo_root sha "
        "source_observation_id trailer_bound"
    ),
    "tracker.assign": _keys("item_id person_id repo_root retract role"),
    "tracker.fold_observed_set": _keys("repo_root"),
    "tracker.fold_ownership": _keys("item_id repo_root"),
    "tracker.mint_person": _keys("repo_root"),
    "tracker.push_suggestion": _keys("contract_version event idempotency_key repo_root"),
    "tracker.render_status": _keys("item_id repo_root"),
    "updatedocs.sweeps": _keys("dry_run gates overrides repo_root settings_home"),
    "warm_guard.evaluate": _keys("payload"),
    "warp.consumed_cleanup": _keys("dry_run harvest_committed_sha runs"),
    "workday.stitch_sidecar_into_summary": _keys("marker sidecar_path summary_path"),
    "workstream_complete.stand_down_watchers": _keys("repo_root session_id"),
}
