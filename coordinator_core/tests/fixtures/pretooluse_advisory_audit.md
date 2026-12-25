# PreToolUse advisory budget

The C0 measurement and its original decisions are preserved at `87b70944380` in this file.
The fixed corpus has 182 payloads. Run `python -m coordinator_core.advisory_census --replay coordinator_core/tests/fixtures/pretooluse_advisory_corpus.jsonl` to compare the current output with the limits in `pretooluse_advisory_baseline.json`.

## Current limits

A site keeps the lower of the previous allowance and the latest replay. The median limit stays at 179 bytes.
The approval sentinel exceeded its allowance before R6. In-process search also ran five times against a limit of four.
Both still count as replay failures.
The same 186 bytes now belong to the Opus grant check. Removing the model-pin label transfers its one allowance there.

| site | bytes | fires | file | failure it names | verdict |
|---|---|---|---|---|---|
| agent:block-unenumerated-agent-type | 190 | 1 | hooks/block_unenumerated_agent_type.py | measured-live unenumerated `hookprobe-named` dispatch, docs/plans/2026-08-10-deny-unenumerated-agent-types-at-dispatch.md | gate |
| bash:git-commit-safe-commit-advise | 349 | 2 | bash_guards/_dc_commit.py :: check_git_commit_safe_commit_advise | DR-020, DR-008, regression (tests) | gate |
| bash:grep-via-bash-rewrite | 96 | 1 | bash_guards/_dc_rewrites.py :: check_grep_via_bash_rewrite | 879-process stall incident (file header), DR-290 (test) | gate |
| bash:inprocess-search | 846 | 4 | bash_guards/guard_inprocess_search.py | DR-009, incident, regression | gate |
| hooks.block_ungranted_opus_subagent:check | 702 | 3 | hooks/block_ungranted_opus_subagent.py | state/audits/2026-09-18-why-the-opus-subagent-guard-did-not-fire.md, measured live | gate |
| hooks.enforce_agent_dispatch_mode:_handler | 154 | 1 | hooks/enforce_agent_dispatch_mode.py | none; one fire per dispatch, a steering nudge | keep |
| hooks.nudge_workflow_authoring_trampoline:_handler | 201 | 1 | hooks/nudge_workflow_authoring_trampoline.py | none; already once per session by its own sentinel | keep |
| hooks.preuse_search_dispatch:_chain | 141 | 1 | hooks/preuse_search_dispatch.py | none; already once per (session, agent, shape) by sentinel; DoE-requested adoption nudge (state/cross-repo/inbox/2026-09-25-coordinator-content-repo-em-example-retrieval-repo-adoption-hooks.md), a delete is the APM's call | keep |
| hooks.preuse_sendmessage_dispatch:_chain | 76 | 1 | hooks/preuse_sendmessage_dispatch.py | none; already once per agent | keep |

The first measurement, the duplicate-message analysis and the list of skill legs outside the corpus remain in the original audit at `87b70944380`.
