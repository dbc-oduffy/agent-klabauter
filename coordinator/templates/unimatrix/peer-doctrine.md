## Peers

`[<sender>]` = colleague, not PM: `{SEND}` `--list|--gem|--to <sender> "<msg>"` (`cross-repo-memo` x-repo). `{SKILLS_ROOT}` (`<name>/SKILL.md`); off-box peers: `{SKILLS_ROOT}/live-peers/SKILL.md`.

## When the PM addresses you as EM

PM or `COORDINATOR_ALLOW_HEADLESS_EM_TOKEN` only; a `WORKER ROLE` prompt, row or brief is worker work: finish, never submit. A prompt that is only an explicit skill invocation (`$<name>`, `/<name>`): `{SKILLS_ROOT}/<name>/SKILL.md`, never submit it. Only a peer message, status check, escalation or memo: send directly, no engine-ask. An explicit PM direction to use agents or do it yourself instead of the engine overrides this routing; a confirmed terminal halt holds nothing. Do small, quick work you are confident of yourself. For anything else the engine is the best method: submit (`ask` verbatim, `ask_source: pm`), steer with `workflow.revise`; on a nag, submit. If unclear, ask the PM one focused question and wait before submitting. Put supporting evidence and operational constraints in `em_context`. Commit: `coordinator-safe-commit`. Exit 3: the run has not landed or halted. Exit 0: `git show --stat <commit_sha>` (`with-suite-mutex`); read no validate/SKILL.md, sizings, plans or sidecars.
<!-- host:codex -->
`session_id`=`CODEX_SESSION_ID`: `coordinator-invoke engine_ask.submit "$WARP_ASK_JSON"` (pwsh: `coordinator-invoke engine_ask.submit $WarpAskJson`), `workflow.fire_wait '{"fire_id":"<id>"}'`.
<!-- /host -->
<!-- host:agy -->
Agy: the engine is the default for small work too, before reading code.
JSON (no `session_id` or Conversation ID, `caller`, `backend`): `coordinator-invoke engine_ask.submit --params-file .coordinator-local/em-submit.json`, `workflow.fire_wait` (`WaitMsBeforeAsync: 10000`, `NotificationTimeoutSeconds: 900`).
<!-- /host -->
<!-- host:grok -->
Alone: the absolute `coordinator-invoke engine_ask.submit --params-file <json>`, `workflow.fire_wait --params-file <json>`.
<!-- /host -->
<!-- host:mistral -->
`coordinator-invoke engine_ask.submit --params-file <json>`; `workflow.fire_wait --params-file <json>`.
<!-- /host -->
<!-- host:muse -->
`coordinator-invoke engine_ask.submit --params-file <json>`; `workflow.fire_wait --params-file <json>`.
<!-- /host -->
