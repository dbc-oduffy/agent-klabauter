# Injector audit (base, before conversions)

Produced by `python -m coordinator_core.injector_census --all` at C0. Bytes are the UTF-8 length of the
model-facing context (additionalContext, deny reason) after the `[coordinator] ` marker, worst fire per
site, measured in the census sandbox with one fixture payload per event, source and matcher tool the
op serves. `fires` is `fires with context / fixtures run`. Verdict: `ok` (leave alone), `pointer`
(convert to a path or query command), `delete` (no consumer acts on it).

- `0 B / 0 fires` means the generic fixture did not trigger the op, not that the op is proven silent: C1 to C4 re-run the census with a payload that fires the leg they convert before calling it `ok`.
- `op not registered on this branch (LookupError)`: `hooks_json_op_map.txt` wires the op but `ipc.get_op_handler` finds no handler at this HEAD (the module is absent or is a SessionStart leg, not an op). It injects nothing here; the verdict is `ok` for the branch and C2c, C2f, C3c, C3f wait on the lineage ruling for the ones parked in `a759c11588`.
- `pretooluse:` rows come from `advisory_census.replay`; their bytes are the mean per fire (a lower bound on the worst fire). C5 owns their pins.
- `hooks.cater_subagent_start` is not an op of `hooks_json_op_map.txt`; C2a measures it through its callers.
- `bin:group-em-box-notice` errors (AttributeError) at this HEAD: the census driver calls `render_sends_pointer`, which only the C4a conversion defines. Before C4a it carries a per-recipient send block (1,467 B at the last measured base).
- `bin:unimatrix-codex-hook-sessionstart` and `bin:unimatrix-host-guard` returned no context under the sandbox payload.

Cap: 300 B. Over-cap or record-pasting sites at this HEAD: 4 of 68 (plus `bin:group-em-box-notice`, unmeasurable until C4a).

| site | bytes | fires | verdict | note |
|---|---|---|---|---|
| hooks.assert_em_role | 151 | 3/3 | ok |  |
| hooks.block_worktree_tool | 216 | 1/2 | ok |  |
| hooks.claude_host_session_registry | 0 | 0/4 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.context_pressure_precompact | 0 | 0/1 | ok | no fixture fire |
| hooks.guard_codex_exec_windows_sandbox | 0 | 0/2 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.guard_config_change_hookstack_selfdefence | 0 | 0/1 | ok | no fixture fire |
| hooks.guard_family_stage_prompt_preamble | 0 | 0/2 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.guard_git_merge_dirty_tree | 0 | 0/2 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.guard_grep_tool_scope | 0 | 0/1 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.guard_home_root_write | 0 | 0/6 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.guard_msys_ps_wait | 0 | 0/2 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.guard_p4_no_submit_mcp | 0 | 0/1 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.guard_recursive_grep_repo_root | 0 | 0/2 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.guard_runaway_spawn | 0 | 0/2 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.guard_self_clone_into_repo | 0 | 0/2 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.nudge_cross_repo_cwd_boundary | 0 | 0/1 | ok | no fixture fire |
| hooks.nudge_named_agent_report_delivery | 0 | 0/1 | ok | no fixture fire |
| hooks.postuse_agent_dispatch | 0 | 0/1 | ok | no fixture fire |
| hooks.postuse_declaration_gate | 0 | 0/3 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.postuse_split_readme_autosync | 0 | 0/3 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.postuse_stop_family_dispatch | 0 | 0/5 | ok | no fixture fire |
| hooks.postuse_subagent_compaction_warning | 0 | 0/1 | ok | no fixture fire |
| hooks.postusefailure_cross_repo_memo_remediate | 0 | 0/1 | ok | no fixture fire |
| hooks.postusefailure_path_fault_advisory | 0 | 0/1 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.pretooluse_config_abs_path_guard | 0 | 0/3 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.preuse_agent_dispatch | 0 | 0/1 | ok | no fixture fire |
| hooks.preuse_monitor_dispatch | 0 | 0/1 | ok | no fixture fire |
| hooks.preuse_search_rag_hint | 0 | 0/2 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.preuse_sendmessage_dispatch | 0 | 0/1 | ok | no fixture fire |
| hooks.preuse_skill_dispatch | 0 | 0/1 | ok | no fixture fire |
| hooks.preuse_workflow_dispatch | 0 | 0/1 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.preuse_write_dispatch | 135 | 4/4 | ok |  |
| hooks.example_retrieval_repo_abort_banner | 0 | 0/2 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.example_retrieval_repo_detect | 0 | 0/3 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.runtime_tripwire_em_check | 0 | 0/2 | ok | no fixture fire |
| hooks.session_start_group_em_autoenter | 0 | 0/3 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.session_start_thread_caps | 0 | 0/3 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.sessionstart_async_dispatch | 0 | 0/3 | ok | no fixture fire |
| hooks.sessionstart_dispatch | 748 | 2/3 | pointer | over-cap (startup 748 B, compact 585 B at the C0 re-run; 2,145 B at the first base measure); composes the SessionStart legs; C1 splits by leg |
| hooks.stop_dispatch | 0 | 0/1 | ok | no fixture fire |
| hooks.subagent_start_unreal_training_notice | 0 | 0/1 | ok | op not registered on this branch (LookupError); injects nothing |
| hooks.subagent_zero_tool_use_detect | 0 | 0/1 | ok | no fixture fire |
| hooks.track_dispatched_agents | 0 | 0/1 | ok | no fixture fire |
| hooks.userpromptexpansion_dispatch | 0 | 0/1 | ok | op not registered on this branch (LookupError); injects nothing |
| pretooluse:agent:block-unenumerated-agent-type | 190 | 1/1 | ok |  |
| pretooluse:agent:enforce-agent-model-pin | 186 | 1/1 | ok |  |
| pretooluse:bash:block-worktree-sentinel-creation | 179 | 1/1 | ok |  |
| pretooluse:bash:git-commit-safe-commit-advise | 175 | 1/1 | ok |  |
| pretooluse:bash:git-no-optional-locks | 129 | 1/1 | ok |  |
| pretooluse:bash:grep-via-bash-rewrite | 185 | 1/1 | ok |  |
| pretooluse:bash:inprocess-search | 212 | 1/1 | ok |  |
| pretooluse:bash:plumbing-and-loops | 442 | 1/1 | pointer | over-cap |
| pretooluse:bash:rewrite-repo-root-search | 173 | 1/1 | ok |  |
| pretooluse:bash:sed-range-read-advise | 146 | 1/1 | ok |  |
| pretooluse:hooks.block_ungranted_opus_subagent:check | 258 | 1/1 | ok |  |
| pretooluse:hooks.enforce_agent_dispatch_mode:_handler | 154 | 1/1 | ok |  |
| pretooluse:hooks.nudge_workflow_authoring_trampoline:_handler | 201 | 1/1 | ok |  |
| pretooluse:hooks.preuse_search_dispatch:_chain | 107 | 1/1 | ok |  |
| pretooluse:hooks.preuse_sendmessage_dispatch:_chain | 76 | 1/1 | ok |  |
| pretooluse:write:block_hand_authored_handoff_creation | 123 | 1/1 | ok |  |
| pretooluse:write:block_sizing_object_schema_violation | 410 | 1/1 | pointer | over-cap |
| pretooluse:write:validate_frontmatter_schema_advisory | 1547 | 1/1 | pointer | over-cap; baseline pins 4,110 B total; C5 lowers |
| bin:hook-run | 122 | 1/1 | ok |  |
| bin:unimatrix-codex-hook-sessionstart | 0 | 0/1 | ok | no fixture fire |
| bin:unimatrix-agy-hook-pretool | 122 | 1/1 | ok |  |
| bin:unimatrix-host-guard | 0 | 0/1 | ok | no fixture fire |
| bin:group-em-box-notice | 0 | 0/1 | pointer | census error AttributeError until C4a defines render_sends_pointer; 1,467 B at last measured base |
| bin:muse-adapter | 25 | 1/1 | ok | framing only; the relayed peer text is not an injector body |
