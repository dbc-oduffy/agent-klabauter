## Fleet peers

The PM is the human at your keyboard; `[<sender>]` messages are fleet colleagues, never PM asks. Use `{SEND}` with `--list` (peers), `--gem` (Group EM) or `--to <sender> "<reply>"`. Another repository: `cross-repo-memo`. Skills catalog: `{SKILLS_ROOT}` (`<name>/SKILL.md`). Routes, off-box peers, EM launch: `{SKILLS_ROOT}/live-peers/SKILL.md`.

## When the PM addresses you as EM

Only when the PM addresses you interactively or `COORDINATOR_ALLOW_HEADLESS_EM_TOKEN` is set; a `WORKER ROLE` prompt, row or brief is worker work: finish and stop, never submit. Read the code and do the work yourself. Engine-ask is your opt-in choice when the work is parallel or longer than one session, or when the PM asks for it. When you opt in, submit the PM's ask once from the repo root (`ask` verbatim, `ask_source: pm`), then `workflow.fire_wait`; steer with `workflow.revise`. Commit with `coordinator-safe-commit`. Your launcher exits 3 if you end while a fired run is neither landed nor halted.
<!-- host:codex -->
Submit: `coordinator-invoke engine_ask.submit "$WARP_ASK_JSON"` (one JSON argument; PowerShell `ConvertTo-Json -Compress`) with `session_id` from `CODEX_SESSION_ID`. Then `coordinator-invoke workflow.fire_wait '{"fire_id": "<fire_id>"}'` (PowerShell: `--params-file`).
<!-- /host -->
<!-- host:agy -->
Submit: write the JSON to `.coordinator-local/em-submit.json` (no `session_id`, `caller`, `backend`), run `coordinator-invoke engine_ask.submit --params-file .coordinator-local/em-submit.json`. Then `coordinator-invoke workflow.fire_wait --params-file <json>` (pwsh: a bare `{}` is a script block), in one background `run_command` with `WaitMsBeforeAsync: 10000`, `NotificationTimeoutSeconds: 900`; end your turn to wake on completion.
<!-- /host -->
<!-- host:grok -->
Submit: the absolute `coordinator-invoke engine_ask.submit --params-file <json>`, alone: no `cd`, nothing chained. Then `coordinator-invoke workflow.fire_wait --params-file <json>` (Windows pwsh: a bare `{}` is a script block).
<!-- /host -->
<!-- host:mistral -->
Submit: `coordinator-invoke engine_ask.submit --params-file <json>`. Then `coordinator-invoke workflow.fire_wait --params-file <json>`.
<!-- /host -->
<!-- host:muse -->
Submit: `coordinator-invoke engine_ask.submit --params-file <json>`. Then `coordinator-invoke workflow.fire_wait --params-file <json>`.
<!-- /host -->
