# Guard routes: write-block

## gr:block-confined-agent-write

- Write: `coordinator_core/write_guards/block_confined_agent_write.py`
- Purpose: confine a confined findings-agent's write-shaped tool calls to its own provisioned sandbox directory, whatever the tool.
- Override: `COORDINATOR_OVERRIDE_CONFINED_AGENT_WRITE`
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-cross-repo-agent-write

- Write: `coordinator_core/write_guards/block_cross_repo_agent_write.py`
- Purpose: advisory-register guard: a dispatched agent's Write/Edit into a registered fleet repo other than its own run repo is flagged unless the run's cross-repo grant ...
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-dev-repo-sentinel-write

- Write: `coordinator_core/write_guards/block_dev_repo_sentinel_write.py`
- Purpose: hard-deny guard closing the file-write leg of the `.coordinator-dev-repo` removal guard.
- Override: `COORDINATOR_OVERRIDE_DEV_REPO_SENTINEL`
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

## gr:block-hand-set-test-verdict

- Write: `coordinator_core/write_guards/block_hand_set_test_verdict.py`
- Purpose: denies a write that sets a test verdict (``test_verdict:`` or a terminal ``status:``) in a run-report sidecar leaf unless the agent the leaf names makes it.
- Override: none found in the module
- Channels: write plane; mechanics in guard-override-keys.md

## gr:block-published-engine-mirror-write

- Write: `coordinator_core/write_guards/block_published_engine_mirror_write.py`
- Purpose: advisory guard.
- Override: none found in the module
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

## gr:block-unauthorized-claude-md-write

- Write: `coordinator_core/write_guards/block_unauthorized_claude_md_write.py`
- Purpose: deny dispatched-subagent Write/Edit/MultiEdit/NotebookEdit to any CLAUDE.md-class surface absent a live session grant.
- Override: `COORDINATOR_OVERRIDE_CLAUDE_MD_WRITE`
- Channels: write plane; mechanics in guard-override-keys.md
