# Guard routes: write-block

## gr:block-completion-monolith-write

- Write: `coordinator_core/write_guards/block_completion_monolith_write.py`
- Purpose: hard-deny guard.
- Override: `COORDINATOR_OVERRIDE_COMPLETION_MONOLITH`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-confined-agent-write

- Write: `coordinator_core/write_guards/block_confined_agent_write.py`
- Purpose: confine a confined findings-agent's write-shaped tool calls to its own provisioned sandbox directory, whatever the tool.
- Override: `COORDINATOR_OVERRIDE_CONFINED_AGENT_WRITE`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-consumed-handoff-edit

- Write: `coordinator_core/write_guards/block_consumed_handoff_edit.py`
- Purpose: hard-deny guard (mixed-shape: the claim-holder continuation leg is SILENT, the non-holder/close-intent legs still hard-deny).
- Override: `COORDINATOR_OVERRIDE_CONSUMED_HANDOFF_EDIT`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-cross-repo-agent-write

- Write: `coordinator_core/write_guards/block_cross_repo_agent_write.py`
- Purpose: advisory-register guard: a dispatched agent's Write/Edit into a registered fleet repo other than its own run repo is flagged unless the run's cross-repo grant ...
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-cutover-phase-hand-edit

- Write: `coordinator_core/write_guards/block_cutover_phase_hand_edit.py`
- Purpose: hard-deny guard.
- Override: `COORDINATOR_OVERRIDE_CUTOVER_PHASE_HAND_EDIT`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-derived-global-doctrine-write

- Write: `coordinator_core/write_guards/block_derived_global_doctrine_write.py`
- Purpose: advisory guard for a direct write to the DERIVED live global-doctrine copy (``~/.claude/CLAUDE.md``).
- Override: `COORDINATOR_OVERRIDE_DERIVED_GLOBAL_DOCTRINE_WRITE`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-dev-repo-sentinel-write

- Write: `coordinator_core/write_guards/block_dev_repo_sentinel_write.py`
- Purpose: hard-deny guard closing the file-write leg of the `.coordinator-dev-repo` removal guard.
- Override: `COORDINATOR_OVERRIDE_DEV_REPO_SENTINEL`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-dev-side-mirror-wiki

- Write: `coordinator_core/write_guards/block_dev_side_mirror_wiki.py`
- Purpose: hard-deny guard.
- Override: `COORDINATOR_OVERRIDE_WIKI_MIRROR`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-disarm-marker-sentinel-write

- Write: `coordinator_core/write_guards/block_disarm_marker_sentinel_write.py`
- Purpose: hard-deny guard closing the file-write leg of the blanket-disarm marker's un-creatable-by-agent boundary.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-drive-root-new-dir-write

- Write: `coordinator_core/write_guards/block_drive_root_new_dir_write.py`
- Purpose: hard-deny guard.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-duplicate-decision-record-id

- Write: `coordinator_core/write_guards/block_duplicate_decision_record_id.py`
- Purpose: hard-deny guard.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-fleet-delegation-write

- Write: `coordinator_core/write_guards/block_fleet_delegation_write.py`
- Purpose: hard-deny guard: the fleet-delegation grant file is not hand-authorable through any file-write tool, for any caller class.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-foreign-family-sidecar-write

- Write: `coordinator_core/write_guards/block_foreign_family_sidecar_write.py`
- Purpose: denies a subagent write into a run-report sidecar leaf named for a DIFFERENT agent of the SAME dispatched family (subagent_type), under ...
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-goals-log-hand-write

- Write: `coordinator_core/write_guards/block_goals_log_hand_write.py`
- Purpose: (no docstring)
- Override: `COORDINATOR_OVERRIDE_GOALS_LOG_WRITE`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-hand-authored-handoff-creation

- Write: `coordinator_core/write_guards/block_hand_authored_handoff_creation.py`
- Purpose: hard-deny guard.
- Override: `COORDINATOR_OVERRIDE_HAND_HANDOFF_WRITE`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-hand-authored-sidecar-creation

- Write: `coordinator_core/write_guards/block_hand_authored_sidecar_creation.py`
- Purpose: hard-deny guard.
- Override: `COORDINATOR_OVERRIDE_HAND_SIDECAR_WRITE`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-hand-set-test-verdict

- Write: `coordinator_core/write_guards/block_hand_set_test_verdict.py`
- Purpose: denies a write that sets a test verdict (``test_verdict:`` or a terminal ``status:``) in a run-report sidecar leaf unless the agent the leaf names makes it.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-home-dir-memo-delivery

- Write: `coordinator_core/write_guards/block_home_dir_memo_delivery.py`
- Purpose: hard-deny guard.
- Override: `COORDINATOR_OVERRIDE_HOME_MEMO_GUARD`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-home-root-write

- Write: `coordinator_core/write_guards/block_home_root_write.py`
- Purpose: hard-deny guard.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-memo-status-hand-edit

- Write: `coordinator_core/write_guards/block_memo_status_hand_edit.py`
- Purpose: hard-deny guard.
- Override: `COORDINATOR_OVERRIDE_MEMO_STATUS_HAND_EDIT`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-oss-mirror-memo-delivery

- Write: `coordinator_core/write_guards/block_oss_mirror_memo_delivery.py`
- Purpose: hard-deny guard.
- Override: `COORDINATOR_OVERRIDE_OSS_MIRROR_MEMO_GUARD`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-priority-ledger-edit

- Write: `coordinator_core/write_guards/block_priority_ledger_edit.py`
- Purpose: hard-deny guard.
- Override: `COORDINATOR_OVERRIDE_PRIORITY_LEDGER_EDIT`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-published-engine-mirror-write

- Write: `coordinator_core/write_guards/block_published_engine_mirror_write.py`
- Purpose: advisory guard.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-sizing-object-schema-violation

- Write: `coordinator_core/write_guards/block_sizing_object_schema_violation.py`
- Purpose: hard-deny guard: refuse a ``state/sizings/*.yaml`` write whose content fails ``sizing-object.schema.json``, catching at write time what previously only ...
- Override: `COORDINATOR_OVERRIDE_SIZING_SCHEMA_BLOCK`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-subagent-archive-write

- Write: `coordinator_core/write_guards/block_subagent_archive_write.py`
- Purpose: Python engine-ification of DoE's retired ``coordinator/hooks/scripts/block-subagent-archive-write.sh`` PreToolUse hook (deleted 2026-07-16, DoE ``2f8b8450``).
- Override: `COORDINATOR_OVERRIDE_SUBAGENT_ARCHIVE`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-subagent-grant-record-write

- Write: `coordinator_core/write_guards/block_subagent_grant_record_write.py`
- Purpose: deny a dispatched subagent's Write/Edit/MultiEdit/NotebookEdit to the CLAUDE.md write-grant record itself.
- Override: `COORDINATOR_OVERRIDE_SUBAGENT_GRANT_RECORD_WRITE`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-subagent-guard-grant-write

- Write: `coordinator_core/write_guards/block_subagent_guard_grant_write.py`
- Purpose: deny a dispatched subagent's Write/Edit/MultiEdit/NotebookEdit against EITHER EM-guard-grant artifact: the durable record, or the DR-260 unlock sentinel itself.
- Override: `COORDINATOR_OVERRIDE_SUBAGENT_GUARD_GRANT_WRITE`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-subagent-plan-body-write

- Write: `coordinator_core/write_guards/block_subagent_plan_body_write.py`
- Purpose: Python engine-ification of DoE's retired ``coordinator/hooks/scripts/block-subagent-plan-body-write.sh`` PreToolUse hook (deleted 2026-07-16, DoE ``2f8b8450``).
- Override: `COORDINATOR_OVERRIDE_SUBAGENT_PLAN_BODY`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-unauthorized-claude-md-write

- Write: `coordinator_core/write_guards/block_unauthorized_claude_md_write.py`
- Purpose: deny dispatched-subagent Write/Edit/MultiEdit/NotebookEdit to any CLAUDE.md-class surface absent a live session grant.
- Override: `COORDINATOR_OVERRIDE_CLAUDE_MD_WRITE`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-worktree-sentinel-write

- Write: `coordinator_core/write_guards/block_worktree_sentinel_write.py`
- Purpose: hard-deny guard.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md
